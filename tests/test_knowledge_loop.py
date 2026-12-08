import json
import unittest
from unittest.mock import Mock, patch

from app.generate import Answer
from app.knowledge_loop import LoopLimits, run_knowledge_loop
from app.orchestrator import OrchestrationError
from app.retrieve import RetrievedChunk
from app.tools import ToolContext


def chunk(number, content, tags=("public",)):
    return RetrievedChunk(number, number, f"project-{number}.md", "项目记录", 0, content, .9, tags)


def search(query):
    return {"tool": "search_documents", "args": {"query": query}}


def finish(ids):
    return {"tool": "answer_with_citations", "args": {"chunk_ids": ids}}


def generator(actions):
    model = Mock(timeout=10, max_retries=0)
    model.complete.side_effect = [
        Answer(text=json.dumps(a, ensure_ascii=False) if isinstance(a, dict) else a,
               prompt_tokens=30, completion_tokens=20, model="scripted-demo")
        for a in actions
    ]
    return model


class KnowledgeLoopTest(unittest.TestCase):
    def setUp(self):
        # These tests isolate model/tool control flow; DB freshness has separate coverage.
        validation = patch("app.knowledge_loop.validate_evidence")
        validation.start()
        self.addCleanup(validation.stop)

    def ctx(self, model):
        return ToolContext(Mock(), Mock(), ("public",), model)

    def test_enough_evidence_after_one_search(self):
        model = generator([search("竹档"), finish([1]), "竹档每晚480元[1]。"])
        with patch("app.tools.retrieve", return_value=[chunk(1, "竹档每晚480元")]):
            result = run_knowledge_loop(self.ctx(model), "竹档每晚多少？")
        self.assertEqual([e.tool for e in result.events], ["search_documents", "answer_with_citations"])
        self.assertEqual([c.chunk.chunk_id for c in result.answer.citations], [1])

    def test_empty_search_can_continue(self):
        model = generator([search("生僻说法"), search("住宿期限"), finish([2]), "期限为五天[1]。"])
        with patch("app.tools.retrieve", side_effect=[[], [chunk(2, "住宿期限为五天")]]):
            result = run_knowledge_loop(self.ctx(model), "住宿期限？")
        second_prompt = json.loads(model.complete.call_args_list[1].args[0][1]["content"])
        self.assertEqual(second_prompt["previous_searches"], [{"query": "生僻说法", "chunk_ids": []}])
        self.assertEqual(result.events[-1].summary["search_origins"], {"2": [1]})
        self.assertEqual([c.chunk.chunk_id for c in result.answer.citations], [2])

    def test_only_visible_half_is_answered(self):
        city = chunk(1, "岚津属于竹档", ("travel-directory",))
        rate = chunk(2, "竹档每晚480元", ("travel-rates",))
        model = generator([search("岚津"), search("竹档限额"), finish([1]),
                           "岚津属于竹档[1]。现有资料未覆盖金额。"])
        def retrieve(conn, embedder, query, *, principal_tags, **kwargs):
            candidates = [city] if query == "岚津" else [rate]
            return [c for c in candidates if set(c.acl_tags).intersection(principal_tags)]

        ctx = ToolContext(Mock(), Mock(), ("travel-directory",), model)
        with patch("app.tools.retrieve", side_effect=retrieve):
            result = run_knowledge_loop(ctx, "岚津是什么档级，住宿多少钱？")
        self.assertEqual([e.summary["result_count"] for e in result.events[:-1]], [1, 0])
        self.assertEqual([c.chunk.chunk_id for c in result.answer.citations], [1])
        self.assertNotIn("480", str(model.complete.call_args_list))
        self.assertIn("未覆盖金额", result.answer.text)

    def test_model_reads_results_and_combines_evidence(self):
        model = generator([search("项目A延期"), search("组件B发布"),
                           finish([1, 2]), "A受B阻塞[1]，B因测试未通过推迟[2]。"])
        with patch("app.tools.retrieve", side_effect=[
            [chunk(1, "A依赖组件B，B发布推迟。")], [chunk(2, "B的回归测试未通过。")],
        ]):
            result = run_knowledge_loop(self.ctx(model), "A为什么延期")
        self.assertEqual(len(result.answer.citations), 2)
        self.assertEqual(result.events[-1].summary["search_origins"], {"1": [0], "2": [1]})
        second_prompt = model.complete.call_args_list[1].args[0][1]["content"]
        self.assertIn("A依赖组件B", second_prompt)
        self.assertEqual(result.events[1].validated_args["query"], "组件B发布")

    def test_repeat_stops_before_duplicate_execution(self):
        model = generator([search("项目 A"), search("项目  A")])
        with patch("app.tools.retrieve", return_value=[]) as retrieve:
            with self.assertRaisesRegex(OrchestrationError, "repeated_call"):
                run_knowledge_loop(self.ctx(model), "why")
        self.assertEqual(retrieve.call_count, 1)

    def test_unknown_citation_denied(self):
        with self.assertRaises(OrchestrationError) as caught:
            run_knowledge_loop(self.ctx(generator([finish([999])])), "why")
        self.assertEqual(caught.exception.events[-1].decision, "denied")

    def test_acl_leak_never_reaches_model(self):
        model = generator([search("secret")])
        with patch("app.tools.retrieve", return_value=[chunk(1, "SECRET", ("finance",))]):
            with self.assertRaises(OrchestrationError):
                run_knowledge_loop(self.ctx(model), "why")
        self.assertEqual(model.complete.call_count, 1)

    def test_step_limit(self):
        with patch("app.tools.retrieve", return_value=[]):
            with self.assertRaisesRegex(OrchestrationError, "step_limit"):
                run_knowledge_loop(self.ctx(generator([search("q")])), "why",
                                   limits=LoopLimits(max_steps=1))

    def test_token_limit(self):
        model = generator([])
        with self.assertRaisesRegex(OrchestrationError, "token_limit"):
            run_knowledge_loop(self.ctx(model), "why", limits=LoopLimits(token_budget=1))
        model.complete.assert_not_called()


class LoopLifecycleTest(unittest.TestCase):
    def ctx(self, model):
        return ToolContext(Mock(), Mock(), ("public",), model)

    def test_usage_includes_planner_and_answer(self):
        model = generator([search("q"), finish([1]), "回答[1]"])
        with patch("app.knowledge_loop.validate_evidence"), \
                patch("app.tools.retrieve", return_value=[chunk(1, "原文")]):
            result = run_knowledge_loop(self.ctx(model), "q")
        self.assertEqual((result.usage.prompt_tokens, result.usage.completion_tokens), (90, 60))
        self.assertEqual(result.usage.budget_tokens, 150)
        self.assertTrue(result.usage.complete)

    def test_invalid_model_output_keeps_usage_and_stop_reason(self):
        model = generator(["not JSON"])
        with self.assertRaises(OrchestrationError) as caught:
            run_knowledge_loop(self.ctx(model), "q")
        self.assertEqual(caught.exception.stop_reason, "invalid_action")
        self.assertEqual(caught.exception.usage.total_tokens, 50)
        self.assertEqual(caught.exception.events, ())

    def test_missing_model_is_auditable(self):
        with self.assertRaises(OrchestrationError) as caught:
            run_knowledge_loop(self.ctx(None), "q")
        self.assertEqual(caught.exception.stop_reason, "model_unavailable")

    def test_busy_loop_rejects_before_model_work(self):
        model = generator([])
        with patch("app.knowledge_loop._LOOP_SLOTS") as slots:
            slots.acquire.return_value = False
            with self.assertRaises(OrchestrationError) as caught:
                run_knowledge_loop(self.ctx(model), "q")
            slots.release.assert_not_called()
        self.assertEqual(caught.exception.stop_reason, "loop_busy")
        model.complete.assert_not_called()

    def test_timeout_keeps_unknown_usage_reservation_and_external_slot(self):
        import threading
        from app.knowledge_loop import BudgetedGenerator, LoopStopped
        release, done = threading.Event(), threading.Event()
        slots = threading.BoundedSemaphore(1)
        model = Mock(timeout=10, max_retries=0)

        def blocked(*args, **kwargs):
            try:
                release.wait(2)
                return Answer(text="late", prompt_tokens=1, completion_tokens=1)
            finally:
                done.set()

        model.complete.side_effect = blocked
        budget = BudgetedGenerator(model, LoopLimits(timeout_seconds=0.05))
        try:
            with patch("app.knowledge_loop._MODEL_SLOTS", slots):
                with self.assertRaisesRegex(LoopStopped, "timeout"):
                    budget.complete([])
            self.assertFalse(budget.usage.complete)
            self.assertGreater(budget.usage.budget_tokens, 0)
            self.assertFalse(slots.acquire(blocking=False), "still-running call must retain its slot")
        finally:
            release.set()
            self.assertTrue(done.wait(2))

    def test_disconnect_cancels_before_any_model_call(self):
        import threading
        cancelled = threading.Event()
        cancelled.set()
        model = generator([])
        with self.assertRaises(OrchestrationError) as caught:
            run_knowledge_loop(self.ctx(model), "q", cancelled=cancelled)
        self.assertEqual(caught.exception.stop_reason, "cancelled")
        model.complete.assert_not_called()

    def test_embedding_wait_is_bounded(self):
        import threading
        from app.knowledge_loop import BudgetedEmbedder, BudgetedGenerator, LoopStopped
        release, done = threading.Event(), threading.Event()
        embedder = Mock()

        def blocked(texts):
            try:
                release.wait(2)
                return [[1.0]]
            finally:
                done.set()

        embedder.embed.side_effect = blocked
        budget = BudgetedGenerator(None, LoopLimits(timeout_seconds=0.05))
        try:
            with self.assertRaisesRegex(LoopStopped, "timeout"):
                BudgetedEmbedder(embedder, budget).embed(["q"])
        finally:
            release.set()
            self.assertTrue(done.wait(2))


class EvidenceValidationTest(unittest.TestCase):
    def test_changed_missing_or_hidden_evidence_is_rejected(self):
        from app.knowledge_loop import LoopStopped, validate_evidence
        c = chunk(1, "original")
        row = (c.chunk_id, c.document_id, c.source_path, c.chunk_index, c.content, c.acl_tags)
        for rows in ([], [(*row[:4], "changed", row[5])], [(*row[:5], ("hr",))]):
            with self.subTest(rows=rows):
                conn = Mock()
                conn.execute.return_value.fetchall.return_value = rows
                with self.assertRaisesRegex(LoopStopped, "evidence_changed"):
                    validate_evidence(ToolContext(conn, Mock(), ("public",)), {1: c})
                self.assertEqual(conn.execute.call_args.args[1], ([1], ["public"]))
