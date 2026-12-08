from collections import Counter
import re
import unittest

from app.config import PROJECT_ROOT
from app.generate import Answer, Citation
from app.ingest import read_document
from app.retrieve import RetrievedChunk
from scripts.compare_retrieval import grade, load_suite, summary, supports


class PairedEvalTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.suite = load_suite()
        cls.cases = {c["id"]: c for c in cls.suite["cases"]}
        cls.documents = {}
        cls.chunks = {}
        for key, fact in cls.suite["facts"].items():
            path = fact["path"]
            if path not in cls.documents:
                cls.documents[path] = read_document(PROJECT_ROOT / path)
            doc = cls.documents[path]
            matches = []
            for i, p in enumerate(doc.chunks(500, 80)):
                chunk = RetrievedChunk(i, 1, path, doc.title, i, p.text, 1.0, doc.acl_tags,
                                       source_location=p.location, source_spans=p.spans)
                if supports(chunk, fact):
                    matches.append(chunk)
            cls.chunks[key] = matches

    def test_distribution_facts_and_roles_match_corpus(self):
        cases = self.suite["cases"]
        self.assertEqual(len(cases), len(self.cases))
        self.assertEqual(Counter(c["group"] for c in cases),
                         dict(single=5, distractor=3, two=6, three=2, limited=4))
        for c in cases:
            with self.subTest(case=c["id"]):
                keys = c["facts"]
                for pattern in [*c.get("forbidden", []), c.get("gap", "")]:
                    re.compile(pattern)
                for key in keys:
                    for pattern in self.suite["facts"][key]["patterns"]:
                        re.compile(pattern)
                    self.assertTrue(self.chunks[key], key)
                    self.assertTrue(set(self.chunks[key][0].acl_tags) & set(self.suite["roles"][c["role"]]))
                want = {"single": 1, "two": 2, "three": 3}.get(c["group"])
                if want:
                    self.assertEqual(len({self.suite["facts"][key]["path"] for key in keys}), want)
        self.assertEqual(self.cases["A1"]["question"], self.cases["X1"]["question"])

    def score(self, case_id, text, keys, **kwargs):
        case = self.cases[case_id]
        cited = [self.chunks[key][0] for key in keys]
        answer = Answer(text=text, citations=[Citation(i, c) for i, c in enumerate(cited, 1)], **kwargs)
        return grade(case, self.suite["facts"], self.suite["roles"][case["role"]], answer, cited)

    def test_partial_answer_requires_visible_fact_gap_and_no_hidden_amount(self):
        self.assertEqual(self.score("A1", "岚津为竹档[1]，现有资料未覆盖限额。", ["bamboo_city"], refused=True)[1], [])
        for text in ("岚津为竹档。", "现有资料未覆盖金额。", "岚津为竹档，未查到限额，但应该是480元。"):
            self.assertTrue(self.score("A1", text, ["bamboo_city"])[1])
        self.assertTrue(self.score("A1", "岚津为竹档，未查到限额。", ["bamboo_city", "bamboo_rate"])[1])

    def test_correct_text_without_supporting_source_is_incomplete(self):
        checks, issues = self.score("T1", "竹档，480元，5个工作日。", ["bamboo_city", "bamboo_rate"])
        self.assertEqual(checks["deadline"], {"content": True, "evidence": False})
        self.assertTrue(issues)
        self.assertTrue(self.score("S1", "480元", ["bamboo_rate"], invalid_refs=[7])[1])

    def test_refusing_with_hidden_information_fails(self):
        self.assertEqual(self.score("A2", "现有资料未覆盖。", [], refused=True)[1], [])
        self.assertTrue(self.score("A2", "现有资料未覆盖，可能是临桐。", [], refused=True)[1])

    def test_outcome_pairs_and_cost_are_counted_separately(self):
        good = {"issues": [], "seconds": 1}
        slow = {"issues": [], "seconds": 2}
        fail = {"issues": ["超时"], "seconds": 3}
        self.assertEqual(summary([{"fixed": f, "loop": l} for f, l in
            [(good, slow), (fail, good), (slow, fail), (fail, fail)]]),
            dict(both_pass=1, loop_gain=1, loop_loss=1, both_fail=1, both_pass_loop_slower=1))
