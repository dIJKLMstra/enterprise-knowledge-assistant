"""工具层与 guardrail 的测试（ADR 0004）。

不打真实 API、不加载模型：这里测的是「模型不可信时外壳怎么处理」，
以及「一次调用能不能被完整还原」。

重点不是「工具能跑通」，而是五条拒绝路径：参数里塞身份、引用未检索到的 chunk、
空身份、超出调用上限、运行期故障。每一条都必须留痕。

需要真数据库的端到端验证在 tests/test_tools_db.py（默认跳过）。
"""

from __future__ import annotations

import json
import unittest
from unittest.mock import Mock, patch

from app.generate import Answer
from app.retrieve import RetrievedChunk
from app.tools import (
    MAX_TOP_K,
    AuditEvent,
    InvalidToolArgs,
    PermissionDenied,
    ToolBudgetExceeded,
    ToolContext,
    ToolFailure,
    ToolRunner,
)


def _chunk(chunk_id: int, *, acl: tuple[str, ...] = ("public",), score: float = 0.8):
    return RetrievedChunk(
        chunk_id=chunk_id,
        document_id=1,
        source_path="data/samples/hr-leave-policy.md",
        title="员工休假制度",
        chunk_index=chunk_id,
        content=f"第 {chunk_id} 块正文",
        score=score,
        acl_tags=acl,
    )


class _Harness:
    """一个不碰数据库的 runner + 可替换的 retrieve。"""

    def __init__(
        self, principal=("public",), *, results=None, generator=None, max_calls=2, min_score=0.0
    ):
        ctx = ToolContext(
            conn=object(),
            embedder=Mock(name="embedder"),
            principal_tags=principal,
            generator=generator,
            min_score=min_score,
        )
        self.runner = ToolRunner(ctx, max_calls=max_calls)
        self.results = [_chunk(10), _chunk(11), _chunk(12)] if results is None else results
        self.retrieve_kwargs: dict = {}
        self._patch = None

    def __enter__(self):
        def fake(conn, embedder, query, **kwargs):
            self.retrieve_kwargs = kwargs
            return self.results

        self._patch = patch("app.tools.retrieve", side_effect=fake)
        self._patch.start()
        return self

    def __exit__(self, *exc):
        self._patch.stop()
        return False

    @property
    def events(self):
        return self.runner.events

    def call(self, tool, args=None):
        return self.runner.call(tool, args)


class ToolContextTest(unittest.TestCase):
    def test_none_principal_is_rejected(self):
        # None 表示「调用方没想清楚」，应该在构造时就炸；要表达「没身份」请传 ()
        with self.assertRaises(ValueError) as ctx:
            ToolContext(conn=object(), embedder=Mock(), principal_tags=None)
        self.assertIn("空元组", str(ctx.exception))

    def test_tags_are_normalized(self):
        ctx = ToolContext(conn=object(), embedder=Mock(), principal_tags=" HR, public ")
        self.assertEqual(ctx.principal_tags, ("hr", "public"))

    def test_empty_principal_is_allowed_and_means_nothing_visible(self):
        ctx = ToolContext(conn=object(), embedder=Mock(), principal_tags=())
        self.assertEqual(ctx.principal_tags, ())


class GuardrailParameterTest(unittest.TestCase):
    """模型试图通过工具参数拓宽权限。"""

    def test_groups_in_args_is_denied_and_recorded(self):
        with _Harness() as h:
            with self.assertRaises(InvalidToolArgs):
                h.call("search_documents", {"query": "年假", "groups": ["hr"]})

        self.assertEqual(len(h.events), 1)
        event = h.events[0]
        self.assertEqual(event.decision, "invalid_args")
        self.assertIn("groups", event.reason)
        # 原始参数必须原样留底，否则审计时看不出攻击长什么样
        self.assertEqual(event.model_args, {"query": "年假", "groups": ["hr"]})
        self.assertIsNone(event.validated_args)
        # 身份仍然来自 ctx，不是模型给的
        self.assertEqual(event.principal_tags, ("public",))

    def test_principal_as_arg_is_denied(self):
        with _Harness() as h:
            with self.assertRaises(InvalidToolArgs):
                h.call("search_documents", {"query": "年假", "principal_tags": ["hr"]})
        self.assertEqual(h.events[0].decision, "invalid_args")

    def test_non_dict_args_are_recorded(self):
        # 参数容器类型不对时也必须留痕。以前这里会抛裸异常且 events 为 0，
        # 直接违反「拒绝也要留痕」。
        for bad in ("abc", 42, ["query"]):
            with self.subTest(args=bad):
                h = _Harness()
                with self.assertRaises(InvalidToolArgs):
                    h.call("search_documents", bad)
                self.assertEqual(len(h.events), 1)
                self.assertEqual(h.events[0].decision, "invalid_args")
                self.assertIn("_invalid_container", h.events[0].model_args)

    def test_non_str_tool_is_recorded(self):
        h = _Harness()
        with self.assertRaises(InvalidToolArgs):
            h.call(123, {"query": "x"})
        self.assertEqual(h.events[0].decision, "invalid_args")

    def test_unknown_tool_is_recorded(self):
        with _Harness() as h:
            with self.assertRaises(InvalidToolArgs):
                h.call("read_file", {"path": "/etc/passwd"})
        self.assertEqual(h.events[0].decision, "invalid_args")
        self.assertIn("未知工具", h.events[0].reason)

    def test_missing_required_arg(self):
        with _Harness() as h:
            with self.assertRaises(InvalidToolArgs):
                h.call("search_documents", {})
        self.assertEqual(h.events[0].decision, "invalid_args")

    def test_empty_query(self):
        with _Harness() as h:
            with self.assertRaises(InvalidToolArgs):
                h.call("search_documents", {"query": "   "})
        self.assertEqual(h.events[0].decision, "invalid_args")

    def test_top_k_out_of_range(self):
        with _Harness() as h:
            with self.assertRaises(InvalidToolArgs):
                h.call("search_documents", {"query": "年假", "top_k": MAX_TOP_K + 1})
        self.assertEqual(h.events[0].decision, "invalid_args")

    def test_top_k_must_be_int_not_bool(self):
        # True 是 int 的子类，但它不是合法的 top_k
        with _Harness() as h:
            with self.assertRaises(InvalidToolArgs):
                h.call("search_documents", {"query": "年假", "top_k": True})
        self.assertEqual(h.events[0].decision, "invalid_args")


class GuardrailIdentityTest(unittest.TestCase):
    def test_empty_principal_returns_no_rows(self):
        # fail-closed 不是报错：返回 0 行、decision=ok
        with _Harness(principal=(), results=[]) as h:
            value = h.call("search_documents", {"query": "年假"})
        self.assertEqual(value, [])
        event = h.events[0]
        self.assertEqual(event.decision, "ok")
        self.assertEqual(event.summary["result_count"], 0)
        self.assertEqual(event.principal_tags, ())

    def test_identity_is_passed_to_retrieve_from_context(self):
        with _Harness(principal="public,hr") as h:
            h.call("search_documents", {"query": "年假"})
        self.assertEqual(h.retrieve_kwargs["principal_tags"], ("public", "hr"))

    def test_validated_args_never_carry_identity(self):
        with _Harness(principal="public,hr") as h:
            h.call("search_documents", {"query": "年假"})
        self.assertEqual(set(h.events[0].validated_args), {"query", "top_k"})


class CitationClosureTest(unittest.TestCase):
    def test_citing_unknown_chunk_is_denied(self):
        with _Harness() as h:
            h.call("search_documents", {"query": "年假"})
            with self.assertRaises(PermissionDenied):
                h.call("answer_with_citations", {"question": "年假?", "chunk_ids": [999]})

        denied = h.events[-1]
        self.assertEqual(denied.decision, "denied")
        self.assertEqual(denied.summary["requested"], [999])
        self.assertEqual(denied.summary["available"], [10, 11, 12])

    def test_citing_before_search_is_denied(self):
        with _Harness() as h:
            with self.assertRaises(PermissionDenied):
                h.call("answer_with_citations", {"question": "年假?", "chunk_ids": [10]})
        self.assertEqual(h.events[0].decision, "denied")

    def test_partial_outside_is_denied(self):
        with _Harness() as h:
            h.call("search_documents", {"query": "年假"})
            with self.assertRaises(PermissionDenied):
                h.call("answer_with_citations", {"question": "年假?", "chunk_ids": [10, 999]})
        self.assertEqual(h.events[-1].decision, "denied")

    def test_empty_chunk_ids_gives_honest_refusal(self):
        # 空列表是合法的：表示「没有可引用的片段」，产出如实拒答。
        # 这与 W2 的 fail-closed 一致 —— 看不见不是报错。
        with _Harness() as h:
            answer = h.call("answer_with_citations", {"question": "年假?", "chunk_ids": []})
        self.assertTrue(answer.refused)
        self.assertFalse(answer.generated)
        self.assertEqual(answer.citations, [])
        self.assertEqual(h.events[-1].decision, "ok")
        self.assertEqual(h.events[-1].summary["chunk_ids"], [])

    def test_chunk_ids_length_is_capped(self):
        # 可用 id 不会超过 top_k；超长输入必须快速拒绝，而不是 O(n²) 卡住
        from app.tools import MAX_CHUNK_IDS

        with _Harness() as h:
            with self.assertRaises(InvalidToolArgs):
                h.call(
                    "answer_with_citations",
                    {"question": "q", "chunk_ids": list(range(MAX_CHUNK_IDS + 1))},
                )
        self.assertEqual(h.events[0].decision, "invalid_args")

    def test_chunk_ids_must_be_list(self):
        with _Harness() as h:
            with self.assertRaises(InvalidToolArgs):
                h.call("answer_with_citations", {"question": "年假?", "chunk_ids": 10})
        self.assertEqual(h.events[0].decision, "invalid_args")

    def test_duplicate_chunk_ids_are_deduped(self):
        # 重复 id 会变成重复引用，白占上下文；去重但保留首次顺序
        with _Harness() as h:
            h.call("search_documents", {"query": "年假"})
            answer = h.call(
                "answer_with_citations", {"question": "年假?", "chunk_ids": [11, 11, 10, 11]}
            )
        self.assertEqual(h.events[-1].decision, "ok")
        self.assertEqual(h.events[-1].summary["chunk_ids"], [11, 10])
        self.assertEqual(h.events[-1].summary["duplicates_dropped"], 2)
        self.assertEqual(len(answer.citations), 2)

    def test_empty_principal_ends_in_refusal_not_denial(self):
        # 空身份：检索 0 行，工具链路仍然能给出「未覆盖」，而不是报 PermissionDenied
        with _Harness(principal=(), results=[]) as h:
            hits = h.call("search_documents", {"query": "年假"})
            answer = h.call(
                "answer_with_citations",
                {"question": "年假?", "chunk_ids": [i.chunk_id for i in hits]},
            )
        self.assertTrue(answer.refused)
        self.assertEqual([e.decision for e in h.events], ["ok", "ok"])

    def test_second_search_replaces_citation_window(self):
        # 「只能引用上一次检索结果」是字面意思：第二次 search 后，第一次的 id 失效。
        runner_ctx = _Harness(max_calls=4)
        with runner_ctx as h:
            h.call("search_documents", {"query": "第一次"})
            h.results = [_chunk(99)]
            h.call("search_documents", {"query": "第二次"})
            with self.assertRaises(PermissionDenied):
                h.call("answer_with_citations", {"question": "q", "chunk_ids": [10]})
            answer = h.call("answer_with_citations", {"question": "q", "chunk_ids": [99]})
        self.assertEqual(h.events[-1].decision, "ok")
        self.assertEqual(h.events[-1].summary["citation_map"], {"1": 99})
        self.assertTrue(answer.citations)

    def test_valid_citation_produces_extractive_answer(self):
        with _Harness(generator=None) as h:
            h.call("search_documents", {"query": "年假"})
            answer = h.call(
                "answer_with_citations", {"question": "年假?", "chunk_ids": [11, 10]}
            )

        self.assertIsInstance(answer, Answer)
        self.assertFalse(answer.generated)
        event = h.events[-1]
        self.assertEqual(event.decision, "ok")
        # 引用编号 -> 真实 chunk id 的映射必须留痕，否则无法还原模型引用了什么
        self.assertEqual(event.summary["citation_map"], {"1": 11, "2": 10})

    def test_llm_answer_records_citation_map(self):
        generator = Mock()
        generator.complete.return_value = Answer(text="年假 5 天 [2]。", model="m")
        with _Harness(generator=generator) as h:
            h.call("search_documents", {"query": "年假"})
            answer = h.call(
                "answer_with_citations", {"question": "年假?", "chunk_ids": [10, 11]}
            )

        self.assertTrue(answer.generated)
        self.assertEqual(h.events[-1].summary["citation_map"], {"2": 11})


class BudgetTest(unittest.TestCase):
    def test_third_call_is_capped(self):
        with _Harness() as h:
            h.call("search_documents", {"query": "年假"})
            h.call("answer_with_citations", {"question": "年假?", "chunk_ids": [10]})
            with self.assertRaises(ToolBudgetExceeded):
                h.call("search_documents", {"query": "再查一次"})

        self.assertEqual(len(h.events), 3)
        self.assertEqual(h.events[-1].decision, "capped")
        self.assertEqual(h.events[-1].call_index, 2)

    def test_denied_calls_still_consume_budget(self):
        # 被拒绝的尝试也占一次调用，否则模型可以靠不断被拒来绕过上限
        h = _Harness()
        with self.assertRaises(InvalidToolArgs):
            h.call("search_documents", {"query": "", "groups": ["hr"]})
        self.assertEqual(h.runner.calls_used, 1)


class TraceTest(unittest.TestCase):
    def test_trace_carries_all_four_groups(self):
        with _Harness(principal="public") as h:
            h.call("search_documents", {"query": "年假"})
            h.call("answer_with_citations", {"question": "年假?", "chunk_ids": [10]})

        payload = json.loads(h.runner.trace_json())
        self.assertEqual(len(payload), 2)
        for index, item in enumerate(payload):
            # 四个字段组：输入 / 工具 / 输出 / 权限判定
            self.assertIn("model_args", item)
            self.assertIn(item["tool"], {"search_documents", "answer_with_citations"})
            self.assertIn("summary", item)
            self.assertEqual(item["principal_tags"], ["public"])
            self.assertEqual(item["call_index"], index)
            self.assertEqual(item["decision"], "ok")

        search = payload[0]
        self.assertEqual(search["summary"]["chunk_ids"], [10, 11, 12])
        self.assertEqual(search["summary"]["acl_filter"], "where-before-limit")
        self.assertEqual(search["summary"]["acl_tags_seen"], ["public"])
        self.assertNotIn("groups", search["validated_args"])

    def test_trace_is_json_serialisable_even_with_failures(self):
        with _Harness() as h:
            with self.assertRaises(InvalidToolArgs):
                h.call("search_documents", {"query": "年假", "groups": ["hr"]})
            with self.assertRaises(PermissionDenied):
                h.call("answer_with_citations", {"question": "x", "chunk_ids": [1]})
        payload = json.loads(h.runner.trace_json())
        self.assertEqual([item["decision"] for item in payload], ["invalid_args", "denied"])

    def test_events_is_read_only(self):
        h = _Harness()
        with self.assertRaises(TypeError):
            h.events[0] = None  # type: ignore[index]

    def test_trace_entries_are_immutable_in_depth(self):
        # frozen dataclass 只挡字段赋值，挡不住改字段里的 dict。
        # 直接改 events[0].model_args 不能影响 trace_json —— 否则 append-only 是假的。
        with _Harness() as h:
            h.call("search_documents", {"query": "年假"})
            snapshot = h.runner.trace_json()
            event = h.events[0]
            event.model_args["query"] = "FORGED"
            event.summary["result_count"] = 999
        self.assertEqual(h.runner.trace_json(), snapshot)

    def test_tool_specs_cannot_be_widened_from_outside(self):
        # 白名单是模块级结构；能被 import 它的人加一个 "groups" 就不是 guardrail 了。
        import app.tools as tools_module

        with self.assertRaises((TypeError, AttributeError)):
            tools_module.TOOL_SPECS["search_documents"]["optional"].add("groups")
        with self.assertRaises(TypeError):
            tools_module.TOOL_SPECS["search_documents"] = {}  # type: ignore[index]

    def test_to_dict_returns_a_copy(self):
        # to_dict 不拷贝的话，消费者改一下返回值就篡改了历史 ——
        # 与「append-only」直接冲突。
        with _Harness() as h:
            h.call("search_documents", {"query": "年假"})
        snapshot = h.runner.trace_json()
        payload = h.events[0].to_dict()
        payload["model_args"]["query"] = "FORGED"
        self.assertEqual(h.runner.trace_json(), snapshot)

    def test_deeply_nested_args_still_leave_a_trace(self):
        # 超深嵌套会让 deepcopy 和 repr 都抛 RecursionError。
        # 兜不住就变成「拒绝但不留痕」，违反本模块第 2 条不变量。
        deep: dict = {"query": "x"}
        cursor = deep
        for _ in range(3000):
            cursor["n"] = {}
            cursor = cursor["n"]
        h = _Harness()
        with self.assertRaises(InvalidToolArgs):
            h.call("search_documents", deep)
        self.assertEqual(len(h.events), 1)
        self.assertEqual(h.events[0].decision, "invalid_args")

    def test_event_to_dict_roundtrip(self):
        event = AuditEvent(
            call_index=0,
            tool="search_documents",
            model_args={"query": "年假"},
            validated_args={"query": "年假", "top_k": 5},
            principal_tags=("public",),
            decision="ok",
            reason="执行完成",
            summary={"result_count": 1},
            elapsed_ms=1.23456,
        )
        payload = event.to_dict()
        self.assertEqual(payload["principal_tags"], ["public"])
        self.assertEqual(payload["elapsed_ms"], 1.235)
        json.dumps(payload)

    def test_model_args_are_deep_snapshotted(self):
        # 调用方事后改自己的嵌套 list，不能篡改历史。浅拷贝挡不住这一层。
        with _Harness() as h:
            ids = [10]
            h.call("search_documents", {"query": "年假"})
            h.call("answer_with_citations", {"question": "q", "chunk_ids": ids})
            before = h.runner.trace_json()
            ids.append(999)  # 只改嵌套 list，不改顶层键
        self.assertEqual(h.runner.trace_json(), before, "嵌套 list 被事后修改，篡改了历史")
        self.assertEqual(h.events[1].model_args["chunk_ids"], [10])


class AclPostcheckTest(unittest.TestCase):
    """第二道防线：不信任 retrieve 一定过滤对了。"""

    def test_leaked_results_are_discarded_and_denied(self):
        # 模拟检索层回归：返回了一条 hr 的片段给只有 public 的身份
        with _Harness(results=[_chunk(10, acl=("hr",))]) as h:
            with self.assertRaises(PermissionDenied):
                h.call("search_documents", {"query": "年假"})

        event = h.events[-1]
        self.assertEqual(event.decision, "denied")
        self.assertEqual(event.summary["acl_postcheck"], "leak")
        self.assertEqual(event.summary["leaked_chunk_ids"], [10])

    def test_leaked_results_cannot_be_cited_afterwards(self):
        # 整批丢弃后，那条 chunk 也不该进入引用窗口
        with _Harness(results=[_chunk(10, acl=("hr",))]) as h:
            with self.assertRaises(PermissionDenied):
                h.call("search_documents", {"query": "年假"})
            with self.assertRaises(PermissionDenied):
                h.call("answer_with_citations", {"question": "q", "chunk_ids": [10]})

    def test_acl_tags_seen_reflects_results_not_identity(self):
        # 身份是 public+hr，但这次只命中 hr 的片段。
        # acl_tags_seen 必须如实反映「返回了什么」，不能是把身份回显一遍 ——
        # 否则审计日志里这一栏永远是 principal 的副本，等于没有证据。
        with _Harness(principal=("public", "hr"), results=[_chunk(10, acl=("hr",))]) as h:
            h.call("search_documents", {"query": "年假"})
        self.assertEqual(h.events[0].summary["acl_tags_seen"], ["hr"])
        self.assertEqual(h.events[0].principal_tags, ("public", "hr"))

    def test_empty_principal_with_leaked_results_is_denied(self):
        # fail-closed 最关键的一格：身份为空（什么都看不到），但检索层返回了片段。
        # 空身份下没有任何标签能相交，所以必须 denied，不能因为「空身份本来就该 0 行」
        # 就跳过复核。
        with _Harness(principal=(), results=[_chunk(10, acl=("hr",))]) as h:
            with self.assertRaises(PermissionDenied):
                h.call("search_documents", {"query": "年假"})
        self.assertEqual(h.events[-1].decision, "denied")
        self.assertEqual(h.events[-1].summary["acl_postcheck"], "leak")

    def test_untagged_chunk_is_denied_for_any_identity(self):
        # 空 acl_tags 的片段对谁都不可见（与 W2 的 fail-closed 一致）
        with _Harness(principal=("public", "hr"), results=[_chunk(10, acl=())]) as h:
            with self.assertRaises(PermissionDenied):
                h.call("search_documents", {"query": "年假"})
        self.assertEqual(h.events[-1].summary["acl_postcheck"], "leak")

    def test_postcheck_passes_for_authorized_results(self):
        with _Harness(results=[_chunk(10, acl=("public",))]) as h:
            h.call("search_documents", {"query": "年假"})
        self.assertEqual(h.events[0].summary["acl_postcheck"], "passed")

    def test_failed_search_clears_citation_window(self):
        # ok -> error -> 再引用第一次的 id 必须失败
        with _Harness(max_calls=4) as h:
            h.call("search_documents", {"query": "第一次"})
            with patch("app.tools.retrieve", side_effect=RuntimeError("库挂了")):
                with self.assertRaises(ToolFailure):
                    h.call("search_documents", {"query": "第二次"})
            with self.assertRaises(PermissionDenied):
                h.call("answer_with_citations", {"question": "q", "chunk_ids": [10]})


class AuditFieldTest(unittest.TestCase):
    """审计字段本身要有守护：删掉某个字段不能让测试还全绿。"""

    def test_invalid_refs_are_recorded(self):
        generator = Mock()
        generator.complete.return_value = Answer(text="结论 [9]。", model="m")
        with _Harness(generator=generator) as h:
            h.call("search_documents", {"query": "年假"})
            h.call("answer_with_citations", {"question": "q", "chunk_ids": [10]})
        summary = h.events[-1].summary
        self.assertEqual(summary["invalid_refs"], [9])
        self.assertEqual(summary["citation_map"], {})

    def test_answer_digest_matches_actual_answer(self):
        # 不能只断言「是个 64 位十六进制」—— 那对任何常量都成立。
        # 必须证明这个哈希真的对应本次回答。
        import hashlib

        with _Harness() as h:
            h.call("search_documents", {"query": "年假"})
            answer = h.call(
                "answer_with_citations", {"question": "q", "chunk_ids": [10]}
            )
        summary = h.events[-1].summary
        expected = hashlib.sha256(answer.text.encode("utf-8")).hexdigest()
        self.assertEqual(summary["answer_sha256"], expected)
        self.assertEqual(summary["answer_chars"], len(answer.text))

    def test_answer_digest_differs_for_different_answers(self):
        with _Harness(max_calls=3) as h:
            h.call("search_documents", {"query": "年假"})
            h.call("answer_with_citations", {"question": "q", "chunk_ids": [10]})
            first = h.events[-1].summary["answer_sha256"]
            h.call("answer_with_citations", {"question": "q", "chunk_ids": [11]})
            second = h.events[-1].summary["answer_sha256"]
        self.assertNotEqual(first, second)

    def test_min_score_is_passed_through(self):
        # 必须用非默认值：ToolContext.min_score 默认就是 0.0，
        # 断言 0.0 区分不了「透传」和「写死 0.0」。
        with _Harness(min_score=0.42) as h:
            h.call("search_documents", {"query": "年假"})
        self.assertEqual(h.retrieve_kwargs["min_score"], 0.42)
        self.assertEqual(h.retrieve_kwargs["top_k"], 5)

    def test_default_min_score_is_zero(self):
        with _Harness() as h:
            h.call("search_documents", {"query": "年假"})
        self.assertEqual(h.retrieve_kwargs["min_score"], 0.0)

    def test_oversized_keys_are_truncated(self):
        # 模型能在 JSON 参数里放任意长的键。只截值不截键，
        # 一条记录就能被单个键撑到上限的 25 倍。
        from app.tools import MAX_AUDIT_STR

        h = _Harness()
        with self.assertRaises(InvalidToolArgs):
            h.call("search_documents", {"A" * (MAX_AUDIT_STR * 25): 1})
        event = h.events[0]
        self.assertLessEqual(len(list(event.model_args)[0]), MAX_AUDIT_STR + 100)
        self.assertLessEqual(len(event.reason), MAX_AUDIT_STR + 100)
        self.assertLess(len(h.runner.trace_json()), MAX_AUDIT_STR * 5)

    def test_oversized_tool_name_is_truncated(self):
        from app.tools import MAX_AUDIT_STR

        h = _Harness()
        with self.assertRaises(InvalidToolArgs):
            h.call("X" * (MAX_AUDIT_STR * 25), {"query": "年假"})
        self.assertLessEqual(len(h.events[0].tool), MAX_AUDIT_STR + 100)
        self.assertLessEqual(len(h.events[0].reason), MAX_AUDIT_STR + 100)

    def test_truncation_marker_cannot_be_forged(self):
        # 截断标记必须带一个模型构造不出来的前缀，
        # 否则读者分不清「模型传的键」和「工具加的标记」。
        from app.tools import AUDIT_MARKER

        h = _Harness()
        with self.assertRaises(InvalidToolArgs):
            h.call("search_documents", {AUDIT_MARKER: 1, "query": "x"})
        self.assertNotIn(AUDIT_MARKER, h.events[0].model_args)

    def test_non_string_keys_are_rejected_with_a_trace(self):
        # 混合类型键以前会在 sorted() 抛裸 TypeError，且在 record() 之前 ——
        # 变成「拒绝但不留痕」。
        h = _Harness()
        with self.assertRaises(InvalidToolArgs):
            h.call("search_documents", {"query": "x", 1: 2, "z": 3})
        self.assertEqual(len(h.events), 1)
        self.assertEqual(h.events[0].decision, "invalid_args")

    def test_oversized_args_are_truncated(self):
        from app.tools import MAX_AUDIT_STR

        h = _Harness()
        with self.assertRaises(InvalidToolArgs):
            h.call("search_documents", {"query": "年" * (MAX_AUDIT_STR * 3), "groups": ["hr"]})
        self.assertLessEqual(len(h.events[0].model_args["query"]), MAX_AUDIT_STR + 100)
        from app.tools import AUDIT_MARKER

        self.assertIn(AUDIT_MARKER, h.events[0].model_args["query"])


class ErrorPathTraceTest(unittest.TestCase):
    def test_retrieve_failure_is_recorded_as_error(self):
        with patch("app.tools.retrieve", side_effect=RuntimeError("库挂了")):
            h = _Harness()
            with self.assertRaises(ToolFailure):
                h.call("search_documents", {"query": "年假"})
        self.assertEqual(h.events[0].decision, "error")
        self.assertIn("库挂了", h.events[0].reason)

    def test_generator_failure_is_recorded_as_error(self):
        generator = Mock()
        generator.complete.side_effect = RuntimeError("生成挂了")
        with _Harness(generator=generator) as h:
            h.call("search_documents", {"query": "年假"})
            with self.assertRaises(ToolFailure):
                h.call("answer_with_citations", {"question": "年假?", "chunk_ids": [10]})
        self.assertEqual(h.events[-1].decision, "error")


if __name__ == "__main__":
    unittest.main()
