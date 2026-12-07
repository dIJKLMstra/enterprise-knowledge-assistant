"""带引用生成的核心逻辑测试：引用解析、越界编号、无命中兜底。

这里不打真实 API —— 值得测的是「模型输出不可信时我们怎么处理」，
而不是 DeepSeek 的连通性。
"""

from __future__ import annotations

import math
import unittest
import unittest.mock

from app.generate import (
    Answer,
    answer_extractively,
    answer_with_llm,
    build_context,
    is_refusal,
    parse_citations,
)
from app.retrieve import RetrievedChunk


def _chunk(index: int, path: str = "data/samples/hr-leave-policy.md", score: float = 0.8):
    return RetrievedChunk(
        chunk_id=index,
        document_id=1,
        source_path=path,
        title="员工休假制度",
        chunk_index=index,
        content=f"第 {index} 块正文内容。",
        score=score,
    )


class ParseCitationsTest(unittest.TestCase):
    def setUp(self):
        self.results = [_chunk(0), _chunk(1), _chunk(2)]

    def test_extracts_valid_citations(self):
        citations, invalid, cited = parse_citations("年假 5 天 [1]，最多结转 [2]。", self.results)
        self.assertEqual([c.index for c in citations], [1, 2])
        self.assertEqual(invalid, [])
        self.assertEqual(cited, [1, 2])

    def test_deduplicates_repeated_refs(self):
        citations, _, cited = parse_citations("甲 [1] 乙 [1] 丙 [2]", self.results)
        self.assertEqual(cited, [1, 2])
        self.assertEqual(len(citations), 2)

    def test_flags_out_of_range_refs(self):
        _, invalid, cited = parse_citations("结论 [1] 另一个 [9]", self.results)
        self.assertEqual(invalid, [9])
        self.assertEqual(cited, [1])

    def test_ref_zero_is_invalid(self):
        _, invalid, _ = parse_citations("结论 [0]", self.results)
        self.assertEqual(invalid, [0])

    def test_no_citations_at_all(self):
        citations, invalid, cited = parse_citations("完全没有标注的回答。", self.results)
        self.assertEqual((citations, invalid, cited), ([], [], []))

    def test_citation_maps_to_correct_chunk(self):
        citations, _, _ = parse_citations("见 [3]", self.results)
        self.assertEqual(citations[0].chunk.chunk_index, 2)

    def test_bare_numbers_without_brackets_are_ignored(self):
        _, invalid, cited = parse_citations("年假 5 天，2026 年生效。", self.results)
        self.assertEqual((invalid, cited), ([], []))


class BuildContextTest(unittest.TestCase):
    def test_includes_path_and_index(self):
        context = build_context([_chunk(0), _chunk(1)])
        self.assertIn("[1] 来源: data/samples/hr-leave-policy.md", context)
        self.assertIn("[2] 来源: data/samples/hr-leave-policy.md", context)
        self.assertIn("第 0 块", context)

    def test_truncates_very_long_chunks(self):
        long_chunk = RetrievedChunk(
            chunk_id=1,
            document_id=1,
            source_path="a.md",
            title=None,
            chunk_index=0,
            content="字" * 5000,
            score=0.5,
        )
        context = build_context([long_chunk])
        self.assertLess(len(context), 2000)


class ExtractiveFallbackTest(unittest.TestCase):
    def test_no_results_says_not_covered(self):
        answer = answer_extractively([])
        self.assertIn("未覆盖", answer.text)
        self.assertFalse(answer.generated)
        self.assertEqual(answer.citations, [])

    def test_quotes_source_and_marks_not_generated(self):
        answer = answer_extractively([_chunk(0), _chunk(1)])
        self.assertFalse(answer.generated)
        self.assertIn("未调用生成模型", answer.text)
        self.assertIn("data/samples/hr-leave-policy.md", answer.text)
        self.assertEqual(answer.cited_indexes, [1, 2])

    def test_never_invents_citation_beyond_results(self):
        answer = answer_extractively([_chunk(0)])
        self.assertEqual(len(answer.citations), 1)

    def test_external_source_label_matches_the_reader(self):
        answer = answer_extractively([_chunk(0, "/external/policies/leave.txt")])
        self.assertIn("leave.txt（第 1 个片段）", answer.text)
        self.assertNotIn("/external/", answer.text)


class RefusalDetectionTest(unittest.TestCase):
    def test_detects_standard_refusal(self):
        self.assertTrue(is_refusal("现有资料未覆盖该问题。片段只涉及休假与报销。"))

    def test_detects_refusal_with_leading_markdown(self):
        self.assertTrue(is_refusal("**现有资料未覆盖**：参考资料中没有定价条款。"))

    def test_normal_answer_is_not_refusal(self):
        self.assertFalse(is_refusal("年假按司龄为 5 到 15 天 [1]。"))

    def test_refusal_far_into_text_is_not_trusted(self):
        # 先讲了一大段“有依据”的内容，最后才提一句未覆盖 —— 不当成拒答
        text = "年假按司龄计算 [1]。" + "补充说明。" * 20 + "现有资料未覆盖部分细节。"
        self.assertFalse(is_refusal(text))

    def test_refusal_is_not_unsupported(self):
        """如实拒答是护栏生效，不能报成「无依据」告警。"""
        generator = unittest.mock.Mock()
        generator.complete.return_value = Answer(
            text="现有资料未覆盖该问题：片段里没有股票期权条款。", model="m"
        )
        answer = answer_with_llm("股票期权？", [_chunk(0)], generator)
        self.assertTrue(answer.refused)
        self.assertFalse(answer.unsupported)
        self.assertEqual(answer.citations, [])

    def test_refusal_with_background_citation_is_still_refusal(self):
        """拒答时说「只找到相关但不是答案的那条[1]」仍算拒答。

        P6 基线实测：模型回答「现有资料未覆盖年假规则，只提到离职补偿[1]」，
        旧逻辑因为 citations 非空而判成作答。拒答与「顺带标注依据」不矛盾。
        """
        generator = unittest.mock.Mock()
        generator.complete.return_value = Answer(
            text="现有资料未覆盖年假计算规则。给定片段只提到离职补偿[1]。", model="m"
        )
        answer = answer_with_llm("年假怎么算？", [_chunk(0)], generator)
        self.assertTrue(answer.refused)
        self.assertFalse(answer.unsupported)

    def test_answer_without_citation_is_unsupported(self):
        generator = unittest.mock.Mock()
        generator.complete.return_value = Answer(
            text="年假有 20 天，直接申请即可。", model="m"
        )
        answer = answer_with_llm("年假？", [_chunk(0)], generator)
        self.assertFalse(answer.refused)
        self.assertTrue(answer.unsupported)

    def test_cited_answer_is_neither(self):
        generator = unittest.mock.Mock()
        generator.complete.return_value = Answer(text="年假 5 天 [1]。", model="m")
        answer = answer_with_llm("年假？", [_chunk(0)], generator)
        self.assertFalse(answer.refused)
        self.assertFalse(answer.unsupported)
        self.assertEqual(answer.cited_indexes, [1])


class AnswerDataclassTest(unittest.TestCase):
    def test_defaults(self):
        answer = Answer(text="x")
        self.assertEqual(answer.citations, [])
        self.assertTrue(answer.generated)


if __name__ == "__main__":
    unittest.main()
