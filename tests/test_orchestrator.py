"""固定序列编排的测试（ADR 0005）。

不打真实 API、不加载模型：这里测的是「序列是固定的」「两步共享一条轨迹」
「失败时轨迹仍在」。真实 ACL 路径在 tests/test_orchestrator_db.py（默认跳过）。
"""

from __future__ import annotations

import json
import unittest
from unittest.mock import Mock, patch

from app.orchestrator import (
    FIXED_SEQUENCE,
    OrchestrationError,
    OrchestrationResult,
    run_fixed_sequence,
)
from app.retrieve import RetrievedChunk
from app.tools import ToolContext, ToolRunner


def _chunk(chunk_id: int, *, acl: tuple[str, ...] = ("public",)) -> RetrievedChunk:
    return RetrievedChunk(
        chunk_id=chunk_id,
        document_id=1,
        source_path="data/samples/hr-leave-policy.md",
        title="员工休假制度",
        chunk_index=chunk_id,
        content=f"第 {chunk_id} 块正文",
        score=0.8,
        acl_tags=acl,
    )


class _BoomGenerator:
    """生成器故障：用来验证第二步失败时第一步的轨迹不会丢。"""

    model = "boom"

    def complete(self, messages):
        raise RuntimeError("generator down")


class _Harness:
    def __init__(self, *, principal=("public",), results=None, generator=None):
        self.ctx = ToolContext(
            conn=object(),
            embedder=Mock(name="embedder"),
            principal_tags=principal,
            generator=generator,
        )
        self.results = (
            [_chunk(10), _chunk(11), _chunk(12)] if results is None else results
        )
        self.retrieve_kwargs: dict = {}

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

    def run(self, question="年假怎么算", *, top_k=5, runner=None):
        return run_fixed_sequence(self.ctx, question, top_k=top_k, runner=runner)


class FixedSequenceTest(unittest.TestCase):
    def test_sequence_constant_is_exactly_two_steps(self):
        # 想加第三步必须改这个常量并改测试 —— 这是「不加 planner」的机制。
        self.assertEqual(
            FIXED_SEQUENCE, ("search_documents", "answer_with_citations")
        )

    def test_runs_both_steps_in_order_with_one_trace(self):
        with _Harness() as h:
            result = h.run()

        self.assertIsInstance(result, OrchestrationResult)
        self.assertEqual(
            [event.tool for event in result.events], list(FIXED_SEQUENCE)
        )
        self.assertEqual([event.call_index for event in result.events], [0, 1])
        self.assertEqual(
            [event.decision for event in result.events], ["ok", "ok"]
        )

    def test_citation_step_gets_exactly_the_search_output_ids(self):
        with _Harness() as h:
            result = h.run()

        answer_event = result.events[1]
        self.assertEqual(answer_event.model_args["chunk_ids"], [10, 11, 12])
        self.assertEqual(answer_event.validated_args["chunk_ids"], [10, 11, 12])
        self.assertEqual(answer_event.summary["citation_map"], {
            "1": 10, "2": 11, "3": 12
        })

    def test_top_k_is_forwarded_to_search(self):
        with _Harness() as h:
            h.run(top_k=2)

        self.assertEqual(h.retrieve_kwargs["top_k"], 2)
        self.assertEqual(h.retrieve_kwargs["principal_tags"], ("public",))

    def test_both_events_share_principal_and_trace_is_json(self):
        with _Harness(principal=("public", "hr")) as h:
            result = h.run()
            trace = json.loads(result.trace_json())

        self.assertEqual(len(trace), 2)
        self.assertEqual(
            {tuple(item["principal_tags"]) for item in trace},
            {("public", "hr")},
        )
        self.assertEqual(trace[0]["summary"]["search_call_index"], 0)

    def test_empty_search_still_runs_second_step_and_refuses(self):
        # 0 命中不是「跳过第二步」：两步都执行、都留痕，回答如实拒答。
        with _Harness(results=[]) as h:
            result = h.run()

        self.assertEqual(len(result.events), 2)
        self.assertEqual(result.events[1].tool, "answer_with_citations")
        self.assertEqual(result.events[1].summary["chunk_ids"], [])
        self.assertTrue(result.answer.refused)
        self.assertFalse(result.answer.unsupported)

    def test_shared_runner_keeps_a_single_trace(self):
        with _Harness() as h:
            runner = ToolRunner(h.ctx, max_calls=3)
            runner.call("search_documents", {"query": "住宿标准", "top_k": 1})
            result = h.run(runner=runner)

        # 编排没有另起一条轨迹：call_index 连续，前一次调用也在里面。
        self.assertEqual([e.call_index for e in result.events], [0, 1, 2])
        self.assertEqual(
            [e.tool for e in result.events],
            [FIXED_SEQUENCE[0], FIXED_SEQUENCE[0], FIXED_SEQUENCE[1]],
        )

    def test_shared_runner_also_shares_the_call_budget(self):
        # 共享的是同一个 runner，所以预算也共享：已用 1 次后，默认上限 2 的
        # runner 只剩 1 次，第二步会被 capped。这不是 bug，是 guardrail。
        with _Harness() as h:
            runner = ToolRunner(h.ctx)
            runner.call("search_documents", {"query": "住宿标准", "top_k": 1})
            with self.assertRaises(OrchestrationError) as caught:
                h.run(runner=runner)

        events = caught.exception.events
        # 预跑的那次 + 编排的第一步都是 ok，第二步被 capped
        self.assertEqual([e.decision for e in events], ["ok", "ok", "capped"])
        self.assertEqual(events[-1].tool, FIXED_SEQUENCE[1])

    def test_answer_call_index_follows_its_search(self):
        # ADR 0005 §二 的不变式：answer.call_index == search.summary
        # ["search_call_index"] + 1。零偏移时它是 0+1，容易碰巧成立；
        # 这里让检索处于非零位置，才真正测到对应关系。
        with _Harness() as h:
            runner = ToolRunner(h.ctx, max_calls=4)
            runner.call("search_documents", {"query": "预热一", "top_k": 1})
            runner.call("search_documents", {"query": "预热二", "top_k": 1})
            result = h.run(runner=runner)

        search_event, answer_event = result.events[-2], result.events[-1]
        self.assertEqual(search_event.call_index, 2)
        self.assertEqual(
            answer_event.call_index,
            search_event.summary["search_call_index"] + 1,
        )


class SharedRunnerIdentityTest(unittest.TestCase):
    def test_mismatched_ctx_with_runner_is_rejected(self):
        # 传 (public,) 的 ctx + (public,hr) 的 runner：身份会按 runner 走。
        # 静默忽略 ctx 是审计陷阱（回答用了更高权限，调用方却以为没有），
        # 所以在进去之前就抛。
        with _Harness(principal=("public",)) as h:
            other = ToolContext(
                conn=object(),
                embedder=Mock(),
                principal_tags=("public", "hr"),
            )
            with self.assertRaises(ValueError) as caught:
                h.run(runner=ToolRunner(other))
        self.assertIn("runner", str(caught.exception))

    def test_same_ctx_with_runner_is_accepted(self):
        with _Harness(principal=("public", "hr")) as h:
            result = h.run(runner=ToolRunner(h.ctx))
        self.assertEqual(result.events[0].principal_tags, ("public", "hr"))


class FailureTraceTest(unittest.TestCase):
    def test_invalid_question_is_recorded_and_second_step_not_run(self):
        with _Harness() as h:
            with self.assertRaises(OrchestrationError) as caught:
                h.run(question="   ")

        events = caught.exception.events
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].tool, "search_documents")
        self.assertEqual(events[0].decision, "invalid_args")
        # 轨迹在异常对象上也能查
        self.assertEqual(len(json.loads(caught.exception.trace_json())), 1)

    def test_search_error_keeps_partial_trace(self):
        with _Harness() as h:
            with patch("app.tools.retrieve", side_effect=RuntimeError("db down")):
                with self.assertRaises(OrchestrationError) as caught:
                    h.run()

        events = caught.exception.events
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].decision, "error")
        self.assertIn("db down", events[0].reason)

    def test_answer_error_keeps_both_events(self):
        with _Harness(generator=_BoomGenerator()) as h:
            with self.assertRaises(OrchestrationError) as caught:
                h.run()

        events = caught.exception.events
        self.assertEqual([e.tool for e in events], list(FIXED_SEQUENCE))
        self.assertEqual(events[0].decision, "ok")
        self.assertEqual(events[1].decision, "error")
        self.assertIn("generator down", events[1].reason)

    def test_result_trace_is_a_snapshot(self):
        # 编排返回的轨迹是深拷贝；改它不能篡改 runner 的历史。
        with _Harness() as h:
            runner = ToolRunner(h.ctx)
            result = h.run(runner=runner)
            before = runner.trace_json()
            result.events[0].model_args["query"] = "FORGED"

        self.assertEqual(runner.trace_json(), before)


if __name__ == "__main__":
    unittest.main()
