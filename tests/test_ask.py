"""CLI 的判定逻辑测试。

不打真实 API、不加载模型：这里测的是「拿到答案之后怎么判定」，
因为那部分是 README 对外承诺、也最容易在重构中被改错。
"""

from __future__ import annotations

import io
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from app.ask import exit_code, render
from app.generate import Answer, Citation
from app.retrieve import RetrievedChunk


def _chunk() -> RetrievedChunk:
    return RetrievedChunk(
        chunk_id=1,
        document_id=1,
        source_path="data/samples/hr-leave-policy.md",
        title="员工休假制度",
        chunk_index=0,
        content="员工入职满一年后享有带薪年假。",
        score=0.77,
    )


class ExitCodeTest(unittest.TestCase):
    def test_normal_cited_answer_succeeds(self):
        self.assertEqual(exit_code(Answer(text="年假 5 天 [1]", citations=[])), 0)

    def test_unsupported_answer_fails(self):
        self.assertEqual(exit_code(Answer(text="年假 20 天", unsupported=True)), 1)

    def test_refusal_succeeds(self):
        self.assertEqual(
            exit_code(Answer(text="现有资料未覆盖", refused=True)), 0
        )

    def test_extractive_fallback_succeeds(self):
        self.assertEqual(exit_code(Answer(text="原文摘录", generated=False)), 0)


class RenderTest(unittest.TestCase):
    def _render(self, answer: Answer) -> str:
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            render("年假怎么算", answer)
        return buffer.getvalue()

    def test_cited_answer_lists_sources(self):
        answer = Answer(
            text="年假 5 天 [1]",
            citations=[Citation(index=1, chunk=_chunk())],
            cited_indexes=[1],
            model="deepseek-chat",
        )
        output = self._render(answer)
        self.assertIn("data/samples/hr-leave-policy.md", output)
        self.assertIn("0.7700", output)
        self.assertNotIn("警告", output)

    def test_refusal_prints_refusal_not_warning(self):
        answer = Answer(text="现有资料未覆盖该问题。", refused=True, model="m")
        output = self._render(answer)
        self.assertIn("如实拒答", output)
        self.assertNotIn("可信度低", output)

    def test_unsupported_prints_warning(self):
        answer = Answer(text="年假 20 天", unsupported=True, model="m")
        output = self._render(answer)
        self.assertIn("可信度低", output)

    def test_invalid_refs_are_surfaced(self):
        answer = Answer(
            text="年假 5 天 [1] 另一个 [9]",
            citations=[Citation(index=1, chunk=_chunk())],
            invalid_refs=[9],
            model="m",
        )
        output = self._render(answer)
        self.assertIn("不存在的编号 [9]", output)

    def test_token_usage_is_shown(self):
        answer = Answer(
            text="年假 5 天 [1]",
            citations=[Citation(index=1, chunk=_chunk())],
            model="m",
            prompt_tokens=1200,
            completion_tokens=88,
        )
        output = self._render(answer)
        self.assertIn("prompt=1200", output)
        self.assertIn("completion=88", output)


if __name__ == "__main__":
    unittest.main()
