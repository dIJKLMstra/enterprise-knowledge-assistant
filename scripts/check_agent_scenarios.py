"""Run the eight deterministic loop scenarios without Postgres or a model service."""
import sys
import unittest

from tests.test_knowledge_loop import KnowledgeLoopTest, LoopLifecycleTest

SCENARIOS = [
    (KnowledgeLoopTest, "test_enough_evidence_after_one_search"),
    (KnowledgeLoopTest, "test_empty_search_can_continue"),
    (KnowledgeLoopTest, "test_model_reads_results_and_combines_evidence"),
    (KnowledgeLoopTest, "test_only_visible_half_is_answered"),
    (KnowledgeLoopTest, "test_repeat_stops_before_duplicate_execution"),
    (KnowledgeLoopTest, "test_step_limit"),
    (LoopLifecycleTest, "test_timeout_keeps_unknown_usage_reservation_and_external_slot"),
    (KnowledgeLoopTest, "test_token_limit"),
]


if __name__ == "__main__":
    suite = unittest.TestSuite(cls(name) for cls, name in SCENARIOS)
    sys.exit(not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful())
