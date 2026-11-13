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
    def ctx(self, model):
        return ToolContext(Mock(), Mock(), ("public",), model)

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

    def test_limits(self):
        with patch("app.tools.retrieve", return_value=[]):
            with self.assertRaisesRegex(OrchestrationError, "step_limit"):
                run_knowledge_loop(self.ctx(generator([search("q")])), "why",
                                   limits=LoopLimits(max_steps=1))
        model = generator([])
        with self.assertRaisesRegex(OrchestrationError, "token_limit"):
            run_knowledge_loop(self.ctx(model), "why", limits=LoopLimits(token_budget=1))
        model.complete.assert_not_called()
