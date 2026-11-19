"""固定序列 CLI（`app.agent`）的测试（ADR 0005）。

不打真实 API、不加载模型、不连库：这里测的是「用户实际会看到的判定」——
退出码、失败时轨迹打不打印、连接有没有关、`--trace` 输出能不能解析。

repo 已有先例：`tests/test_cli_output.py` 就只测 CLI 的判定逻辑而不跑检索。
这里同理，编排行为本身在 `tests/test_orchestrator.py`。
"""

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app.agent import main, render_trace
from app.generate import Answer, Citation
from app.orchestrator import FIXED_SEQUENCE, OrchestrationError, OrchestrationResult
from app.retrieve import RetrievedChunk
from app.tools import AuditEvent


def _chunk(chunk_id: int = 3) -> RetrievedChunk:
    return RetrievedChunk(
        chunk_id=chunk_id,
        document_id=1,
        source_path="data/samples/hr-leave-policy.md",
        title="员工休假制度",
        chunk_index=0,
        content="员工入职满一年后享有带薪年假。",
        score=0.77,
        acl_tags=("hr",),
    )


def _search_event() -> AuditEvent:
    return AuditEvent(
        call_index=0,
        tool="search_documents",
        model_args={"query": "年假", "top_k": 5},
        validated_args={"query": "年假", "top_k": 5},
        principal_tags=("public", "hr"),
        decision="ok",
        reason="执行完成",
        summary={
            "result_count": 1,
            "chunk_ids": [3],
            "scores": [0.77],
            "acl_tags_seen": ["hr"],
            "acl_filter": "where-before-limit",
            "acl_postcheck": "passed",
            "search_call_index": 0,
        },
        elapsed_ms=1.0,
    )


def _answer_event(*, refused: bool = False) -> AuditEvent:
    return AuditEvent(
        call_index=1,
        tool="answer_with_citations",
        model_args={"question": "年假怎么算", "chunk_ids": [3]},
        validated_args={"question": "年假怎么算", "chunk_ids": [3]},
        principal_tags=("public", "hr"),
        decision="ok",
        reason="执行完成",
        summary={
            "chunk_ids": [3],
            "duplicates_dropped": 0,
            "citation_map": {} if refused else {"1": 3},
            "answer_chars": 10,
            "answer_sha256": "0" * 64,
            "invalid_refs": [],
            "refused": refused,
            "unsupported": False,
            "generated": not refused,
            "model": "extractive" if refused else "deepseek-chat",
            "acl_filter": "where-before-limit",
        },
        elapsed_ms=1.0,
    )


def _settings() -> SimpleNamespace:
    return SimpleNamespace(
        database_url="postgresql://x",
        embedding_provider="fake",
        embedding_model="fake-hashing",
        embedding_dim=128,
        embedding_batch_size=32,
        embedding_max_seq_length=1024,
        embedding_device=None,
        openai_api_key=None,
        openai_base_url="https://api.openai.com/v1",
        deepseek_api_key=None,
        deepseek_model="deepseek-chat",
        deepseek_base_url="https://api.deepseek.com",
        top_k=5,
    )


class _Cli:
    """把 CLI 的四个外部依赖都换成假的，只留判定逻辑在测。"""

    def __init__(self, *, result=None, error=None):
        self.result = result
        self.error = error
        self.conn = Mock(name="conn")
        self.embedder = SimpleNamespace(name="fake-hashing", dim=128, encode=None)

    def __enter__(self):
        self._patches = [
            patch("app.agent.Settings.from_env", return_value=_settings()),
            patch("app.agent.build_embedder", return_value=self.embedder),
            patch("app.agent.connect", return_value=self.conn),
            patch("app.agent.run_fixed_sequence", side_effect=self._orchestrate),
        ]
        for p in self._patches:
            p.start()
        return self

    def _orchestrate(self, ctx, question, *, top_k=5):
        if self.error is not None:
            raise self.error
        return self.result

    def __exit__(self, *exc):
        for p in reversed(self._patches):
            p.stop()
        return False

    def run(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(argv)
        return code, out.getvalue(), err.getvalue()


def _result(*, refused: bool = False, unsupported: bool = False) -> OrchestrationResult:
    chunks = [_chunk()]
    answer = Answer(
        text="现有资料未覆盖" if refused else "年假 5 天 [1]",
        citations=[] if refused else [Citation(index=1, chunk=chunks[0])],
        cited_indexes=[] if refused else [1],
        refused=refused,
        unsupported=unsupported,
        model="extractive",
        generated=False,
    )
    return OrchestrationResult(
        question="年假怎么算",
        chunks=tuple(chunks),
        answer=answer,
        events=(_search_event(), _answer_event(refused=refused)),
    )


class ExitCodeTest(unittest.TestCase):
    def test_normal_answer_exits_zero(self):
        with _Cli(result=_result()) as cli:
            code, out, _ = cli.run(["年假怎么算", "--extractive"])
        self.assertEqual(code, 0)
        self.assertIn("轨迹（search_documents → answer_with_citations）", out)

    def test_refusal_is_not_a_failure(self):
        # 如实拒答是护栏生效，退出码 0（与 app.agent 同语义）
        with _Cli(result=_result(refused=True)) as cli:
            code, out, _ = cli.run(["年假怎么算", "--extractive"])
        self.assertEqual(code, 0)
        self.assertIn("如实拒答", out)

    def test_unsupported_answer_exits_one(self):
        with _Cli(result=_result(unsupported=True)) as cli:
            code, _, _ = cli.run(["年假怎么算", "--extractive"])
        self.assertEqual(code, 1)

    def test_empty_question_exits_two(self):
        with _Cli(result=_result()) as cli:
            code, _, err = cli.run(["   ", "--extractive"])
        self.assertEqual(code, 2)
        self.assertIn("问题不能为空", err)


class FailureTraceTest(unittest.TestCase):
    """编排失败时，用户必须还能看到轨迹 —— 这是 ADR 0005 的核心承诺。"""

    def _error(self) -> OrchestrationError:
        return OrchestrationError(
            "answer_with_citations 失败: 生成超时",
            events=(_search_event(),),
        )

    def test_orchestration_error_exits_two_and_prints_trace(self):
        with _Cli(error=self._error()) as cli:
            code, out, err = cli.run(["年假怎么算", "--extractive"])

        self.assertEqual(code, 2)
        self.assertIn("编排出错", err)
        # 失败路径仍然打印第一步的轨迹
        self.assertIn("search_documents", out)
        self.assertIn("[0]", out)

    def test_orchestration_error_trace_json_is_parseable(self):
        with _Cli(error=self._error()) as cli:
            code, out, _ = cli.run(["年假怎么算", "--extractive", "--trace"])

        self.assertEqual(code, 2)
        marker = out.index("轨迹（")
        payload = json.loads(out[out.index("[", marker):])
        self.assertEqual(len(payload), 1)
        self.assertEqual(payload[0]["tool"], "search_documents")

    def test_connection_is_closed_on_both_paths(self):
        with _Cli(result=_result()) as cli:
            cli.run(["年假怎么算", "--extractive"])
        cli.conn.close.assert_called_once()
        cli.conn.rollback.assert_called_once()

        with _Cli(error=self._error()) as cli:
            cli.run(["年假怎么算", "--extractive"])
        cli.conn.close.assert_called_once()


class TraceRenderingTest(unittest.TestCase):
    def test_trace_json_roundtrips(self):
        events = (_search_event(), _answer_event())
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            render_trace(events, as_json=True)
        out = buffer.getvalue()
        marker = out.index("轨迹（")
        payload = json.loads(out[out.index("[", marker):])
        self.assertEqual([item["tool"] for item in payload], list(FIXED_SEQUENCE))

    def test_summary_mode_shows_decisions(self):
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            render_trace((_search_event(), _answer_event()), as_json=False)
        out = buffer.getvalue()
        self.assertIn("ok", out)
        self.assertIn("chunk_ids=[3]", out)
        self.assertIn("引用映射 {'1': 3}", out)


class UnifiedCliTest(unittest.TestCase):
    def test_show_chunks_prints_complete_content(self):
        result = _result()
        with _Cli(result=result) as cli:
            code, out, _ = cli.run(["年假", "--extractive", "--show-chunks"])
        self.assertEqual(code, 0)
        self.assertIn("----- [1] hr-leave-policy.md#0 -----", out)
        self.assertIn(result.chunks[0].content, out)

    def test_loop_rejects_extractive_options_before_connecting(self):
        for flag in ("--extractive", "--fallback-extractive"):
            with self.subTest(flag=flag), patch("app.agent.connect") as connect:
                with redirect_stderr(io.StringIO()):
                    self.assertEqual(main(["q", "--loop", flag]), 2)
                connect.assert_not_called()

    def test_generation_failure_requires_explicit_fallback(self):
        from app.generate import GenerationError
        from app.orchestrator import run_fixed_sequence
        model = Mock()
        model.complete.side_effect = GenerationError("unavailable")
        for fallback in (False, True):
            with self.subTest(fallback=fallback), _Cli() as cli, \
                    patch("app.agent.run_fixed_sequence", side_effect=run_fixed_sequence), \
                    patch("app.agent.DeepSeekGenerator", return_value=model), \
                    patch("app.tools.retrieve", return_value=[_chunk()]):
                args = ["年假", "--groups", "hr", "--trace"]
                if fallback:
                    args.append("--fallback-extractive")
                code, out, _ = cli.run(args)
                self.assertEqual(code, 0 if fallback else 2)
                if fallback:
                    self.assertIn('"fallback_reason": "generation_error"', out)
                    self.assertIn("未生成", out)
                else:
                    self.assertIn('"decision": "error"', out)


if __name__ == "__main__":
    unittest.main()
