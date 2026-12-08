"""Check the browser evaluation's gold passages against the actual indexed fixtures."""
import json
from pathlib import Path
import unittest

from app.ingest import read_document


ROOT = Path(__file__).resolve().parents[1]


class TravelEvalTest(unittest.TestCase):
    def test_evidence_and_visibility(self):
        suite = json.loads((ROOT / "docs/eval/travel-formats.json").read_text())
        fixtures = ROOT / "data/acceptance/travel"
        roles = {
            "directory": {"travel-directory"},
            "rates": {"travel-rates"},
            "both": {"travel-directory", "travel-rates"},
            "mixed": {"public", "travel-directory", "travel-rates", "travel-procedure"},
        }
        for key, doc in suite["documents"].items():
            with self.subTest(document=key):
                parsed = read_document(fixtures / doc["file"])
                allowed = {role for role, tags in roles.items() if tags.intersection(parsed.acl_tags)}
                self.assertEqual(set(doc["allowed"]), allowed)
                chunks = parsed.chunks(500, 80)
                for item in suite["evidence"].values():
                    if item["doc"] == key:
                        self.assertTrue(any(
                            span["location"] == item["location"] and span["page_number"] == item.get("page")
                            and item["text"] in chunk.text[span["start"]:span["end"]]
                            for chunk in chunks for span in chunk.spans
                        ), item)

        cases = suite["cases"]
        ids = {case["id"] for case in cases}
        self.assertEqual(len(ids), len(cases))
        self.assertTrue(set(suite["smoke"]) <= ids)
        for case in cases:
            with self.subTest(case=case["id"]):
                self.assertIn(case["identity"], roles)
                if case.get("refused"):
                    self.assertTrue(case["forbidden_patterns"])
                else:
                    self.assertTrue(case["answer_patterns"] and case["evidence"])
                for anchor in case["evidence"]:
                    doc = suite["documents"][suite["evidence"][anchor]["doc"]]
                    self.assertIn(case["identity"], doc["allowed"])
