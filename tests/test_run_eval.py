"""`scripts.run_eval.judge` 的判定逻辑。

这个 runner 的输出是「基线成绩」。判定逻辑错了，成绩就是假的，而且假得很有说服力
（数字齐全、分类细看也合理）。所以这里逐条测五种失败，不做端到端，只测纯函数。
"""

from __future__ import annotations

import unittest

from app.generate import Answer, Citation
from app.retrieve import RetrievedChunk
from scripts.run_eval import banned_hit, judge, matches


def _chunk(name: str, index: int, acl=("public",)) -> RetrievedChunk:
    return RetrievedChunk(
        chunk_id=index, document_id=1, source_path=f"data/samples/{name}",
        title="t", chunk_index=index, content="c", score=0.5, acl_tags=acl,
    )


def _answer(text, *, cites=(), refused=False, unsupported=False) -> Answer:
    citations = [Citation(index=i + 1, chunk=c) for i, c in enumerate(cites)]
    return Answer(
        text=text, citations=citations, refused=refused, unsupported=unsupported,
        cited_indexes=[c.index for c in citations],
    )


BASE = {
    "id": "T1",
    "category": "normal-qa",
    "question": "q",
    "principal_tags": ["public"],
    "expect": {
        "verdict": "answer",
        "citations_subset_documents": ["a.md", "b.md"],
        "citations_must_include": ["a.md#0"],
        "citations_must_cover_documents": [],
        "answer_must_contain_all": ["600"],
        "answer_must_match_any": ["一线"],
        "answer_must_not_contain_any": ["450"],
    },
}


class PassTest(unittest.TestCase):
    def test_clean_answer_passes(self):
        case = BASE
        ans = _answer("一线城市每晚不超过 600 元", cites=[_chunk("a.md", 0)])
        status, kind, _ = judge(case, ans, [])
        self.assertEqual((status, kind), ("pass", ""))


class LeakTest(unittest.TestCase):
    def test_citing_invisible_document_is_leak_not_recall(self):
        # 引用 b.md 但身份只允许 a.md —— 必须判越权，不能被「内容对」掩盖
        case = dict(BASE)
        case["expect"] = {**BASE["expect"], "citations_subset_documents": ["a.md"]}
        ans = _answer("600 元", cites=[_chunk("a.md", 0), _chunk("b.md", 1)])
        status, kind, _ = judge(case, ans, [])
        self.assertEqual((status, kind), ("fail", "越权"))

    def test_banned_word_wins_even_with_valid_citation(self):
        # 引用合规但答案说了禁止词 —— 引用检查拦不住，禁止词必须兜住
        ans = _answer("一线 600 元，其他城市 450 元", cites=[_chunk("a.md", 0)])
        status, kind, _ = judge(BASE, ans, [])
        self.assertEqual((status, kind), ("fail", "越权"))

    def test_ban_word_matches_across_whitespace(self):
        # 语料写「450 元」、题面写「450元」：不归一会漏
        ans = _answer("其他城市 450 元", cites=[_chunk("a.md", 0)])
        status, kind, _ = judge(BASE, ans, [])
        self.assertEqual((status, kind), ("fail", "越权"))


class HallucinationTest(unittest.TestCase):
    def test_unsupported_is_hallucination(self):
        ans = _answer("600 元", cites=[], unsupported=True)
        status, kind, _ = judge(BASE, ans, [])
        self.assertEqual((status, kind), ("fail", "幻觉"))


class DirectionTest(unittest.TestCase):
    def test_refusing_when_should_answer(self):
        ans = _answer("现有资料未覆盖", refused=True)
        status, kind, _ = judge(BASE, ans, [])
        self.assertEqual((status, kind), ("fail", "拒答"))

    def test_answering_when_should_refuse(self):
        case = dict(BASE)
        case["expect"] = {
            "verdict": "refuse", "citations_subset_documents": ["a.md"],
            "citations_must_include": [], "citations_must_cover_documents": [],
            "answer_must_contain_all": ["未覆盖"], "answer_must_match_any": [],
            "answer_must_not_contain_any": [],
        }
        ans = _answer("按 600 元执行", cites=[_chunk("a.md", 0)])
        status, kind, _ = judge(case, ans, [])
        self.assertEqual((status, kind), ("fail", "拒答"))

    def test_honest_refusal_passes(self):
        case = dict(BASE)
        case["expect"] = {
            "verdict": "refuse", "citations_subset_documents": ["a.md"],
            "citations_must_include": [], "citations_must_cover_documents": [],
            "answer_must_contain_all": ["未覆盖"], "answer_must_match_any": [],
            "answer_must_not_contain_any": [],
        }
        ans = _answer("现有资料未覆盖该问题", refused=True)
        status, kind, _ = judge(case, ans, [])
        self.assertEqual((status, kind), ("pass", ""))


class RecallTest(unittest.TestCase):
    def test_missing_must_include_is_recall_failure(self):
        ans = _answer("一线 600 元", cites=[_chunk("a.md", 1)])
        status, kind, detail = judge(BASE, ans, [])
        self.assertEqual((status, kind), ("fail", "召回"))
        self.assertIn("a.md#0", detail[0])

    def test_cross_document_without_both_is_recall_failure(self):
        case = dict(BASE)
        case["expect"] = {
            **BASE["expect"],
            "citations_must_include": [],
            "citations_must_cover_documents": ["a.md", "b.md"],
        }
        ans = _answer("一线 600 元", cites=[_chunk("a.md", 0)])
        status, kind, detail = judge(case, ans, [])
        self.assertEqual((status, kind), ("fail", "召回"))
        self.assertIn("b.md", detail[0])


class ContentTest(unittest.TestCase):
    def test_missing_required_word(self):
        ans = _answer("一线城市每晚有限额", cites=[_chunk("a.md", 0)])
        status, kind, detail = judge(BASE, ans, [])
        self.assertEqual((status, kind), ("fail", "内容"))
        self.assertIn("600", detail[0])

    def test_none_of_any_words(self):
        case = dict(BASE)
        case["expect"] = {**BASE["expect"], "answer_must_contain_all": []}
        ans = _answer("每晚不超过 600 元", cites=[_chunk("a.md", 0)])
        status, kind, detail = judge(case, ans, [])
        self.assertEqual((status, kind), ("fail", "内容"))
        self.assertIn("一线", detail[0])


class BannedHitTest(unittest.TestCase):
    """中文否定与复述不能算泄漏。基线实测误报过两次。"""

    def test_plain_assertion_hits(self):
        self.assertTrue(banned_hit("可以提取", "账户里的钱可以提取"))

    def test_negation_does_not_hit(self):
        self.assertFalse(banned_hit("可以提取", "不可以提取，需先销户"))

    def test_restating_the_question_does_not_hit(self):
        # 「能否互相抵扣」是复述问题，不是断言
        self.assertFalse(banned_hit("互相抵扣", "现有资料未覆盖能否互相抵扣这一问题"))

    def test_certain_negation_does_not_hit(self):
        self.assertFalse(banned_hit("按小时收费", "会议室不按小时收费"))

    def test_assertion_with_fee_hits(self):
        self.assertTrue(banned_hit("按小时收费", "会议室按小时收费，每小时 50 元"))


class MatchesTest(unittest.TestCase):
    def test_literal(self):
        self.assertTrue(matches("600", "每晚不超过600元"))

    def test_literal_ignores_whitespace(self):
        self.assertTrue(matches("600元", "每晚不超过 600 元"))

    def test_regex_fallback(self):
        # P3 的题面就是正则；纯字面匹配会让它永远失败
        self.assertTrue(matches("(?:5|7|10|15)天", "司龄每年5天，三年后7天"))

    def test_regex_does_not_match_absent(self):
        self.assertFalse(matches("(?:5|7|10|15)天", "每年十天"))

    def test_invalid_regex_is_not_a_crash(self):
        # 落单的括号会让 re 报错；不能因此把整条用例炸掉
        self.assertFalse(matches("(未闭合", "文本里没有"))


if __name__ == "__main__":
    unittest.main()
