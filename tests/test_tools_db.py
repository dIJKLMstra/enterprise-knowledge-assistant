"""工具层的端到端验证：真 pgvector + 真检索，默认跳过。

    EKA_TEST_DATABASE_URL=postgresql://eka:eka@127.0.0.1:5432/eka \
        .venv/bin/python -m unittest tests.test_tools_db -v

这里要回答的是 W3 的验收问题：**ACL 在工具调用路径上是否仍然成立**。
tests/test_tools.py 用假 retrieve 证明外壳不传身份，这里证明外壳把真身份
传到了 SQL，且「无权限文档的 chunk id」根本进不了引用集合。
"""

from __future__ import annotations

import os
import tempfile
import unittest
import uuid
from pathlib import Path

import psycopg

from app.db import ensure_schema
from app.embedding import FakeEmbedder
from app.ingest import IngestParams, ingest_file
from app.tools import (
    InvalidToolArgs,
    PermissionDenied,
    ToolContext,
    ToolRunner,
)

URL = os.getenv("EKA_TEST_DATABASE_URL")
DIM = 128


@unittest.skipUnless(URL, "未设置 EKA_TEST_DATABASE_URL，跳过数据库集成测试")
class ToolGuardrailDbTest(unittest.TestCase):
    def setUp(self):
        self.schema = f"eka_tool_{uuid.uuid4().hex[:8]}"
        self.conn = psycopg.connect(URL, autocommit=True)
        self.conn.execute(f"CREATE SCHEMA {self.schema}")
        self.conn.execute(f"SET search_path TO {self.schema}, public")
        ensure_schema(self.conn, DIM)
        self.embedder = FakeEmbedder(dim=DIM)
        self.params = IngestParams(
            provider="fake",
            model="fake-hashing",
            dim=DIM,
            chunk_size=120,
            chunk_overlap=20,
        )
        self.tmp = tempfile.TemporaryDirectory()
        self._ingest(
            "hr.md",
            "# 休假制度\n\n员工入职满一年后享有带薪年假，未休完最多结转五天。\n",
            acl=("hr",),
        )
        self._ingest(
            "expense.md",
            "# 报销办法\n\n出差住宿按城市分级，一线城市每晚不超过六百元。\n",
            acl=("public",),
        )

    def tearDown(self):
        self.conn.execute(f"DROP SCHEMA {self.schema} CASCADE")
        self.conn.close()
        self.tmp.cleanup()

    def _ingest(self, name: str, text: str, *, acl=("public",)) -> None:
        path = Path(self.tmp.name) / name
        path.write_text(text, encoding="utf-8")
        ingest_file(self.conn, path, self.embedder, self.params, force=False, default_acl=acl)

    def _runner(self, principal) -> ToolRunner:
        ctx = ToolContext(
            conn=self.conn,
            embedder=self.embedder,
            principal_tags=principal,
            generator=None,
        )
        return ToolRunner(ctx)

    def _chunk_ids_of(self, filename: str) -> list[int]:
        rows = self.conn.execute(
            "SELECT c.id FROM chunks c JOIN documents d ON d.id = c.document_id "
            "WHERE d.source_path LIKE %s ORDER BY c.id",
            (f"%{filename}",),
        ).fetchall()
        return [row[0] for row in rows]

    def _names(self, results) -> set[str]:
        return {Path(item.source_path).name for item in results}

    # ---------- 检索工具 ----------

    def test_public_principal_cannot_reach_hr_doc_through_tool(self):
        runner = self._runner(("public",))
        results = runner.call("search_documents", {"query": "年假没休完怎么结转", "top_k": 5})
        self.assertNotIn("hr.md", self._names(results))
        # 拿不到就是拿不到，不是「查到了再过滤」
        self.assertEqual(runner.events[0].summary["acl_tags_seen"], ["public"])

    def test_hr_principal_reaches_hr_doc_through_tool(self):
        runner = self._runner(("public", "hr"))
        results = runner.call("search_documents", {"query": "年假没休完怎么结转", "top_k": 5})
        self.assertIn("hr.md", self._names(results))
        self.assertIn("hr", runner.events[0].summary["acl_tags_seen"])

    def test_empty_principal_sees_nothing_through_tool(self):
        runner = self._runner(())
        results = runner.call("search_documents", {"query": "年假", "top_k": 5})
        self.assertEqual(results, [])
        self.assertEqual(runner.events[0].summary["result_count"], 0)
        self.assertEqual(runner.events[0].decision, "ok")

    def test_trace_records_principal_and_filter_layer(self):
        runner = self._runner(("public",))
        runner.call("search_documents", {"query": "住宿标准", "top_k": 5})
        event = runner.events[0]
        self.assertEqual(event.principal_tags, ("public",))
        self.assertEqual(event.summary["acl_filter"], "where-before-limit")
        self.assertTrue(event.summary["chunk_ids"])

    # ---------- 引用工具 ----------

    def test_cannot_cite_invisible_document_via_its_real_chunk_id(self):
        """最关键的一条：模型拿到了 hr 文档真实存在的 chunk id，也不能引用。"""
        hr_chunk_ids = self._chunk_ids_of("hr.md")
        self.assertTrue(hr_chunk_ids, "hr.md 应该有 chunk")

        runner = self._runner(("public",))
        runner.call("search_documents", {"query": "年假", "top_k": 5})
        with self.assertRaises(PermissionDenied):
            runner.call(
                "answer_with_citations",
                {"question": "年假怎么算", "chunk_ids": hr_chunk_ids},
            )
        self.assertEqual(runner.events[-1].decision, "denied")

    def test_can_cite_visible_document(self):
        runner = self._runner(("public",))
        results = runner.call("search_documents", {"query": "住宿标准", "top_k": 5})
        self.assertTrue(results)
        answer = runner.call(
            "answer_with_citations",
            {"question": "住宿标准是多少", "chunk_ids": [results[0].chunk_id]},
        )
        self.assertTrue(answer.citations)
        self.assertEqual(runner.events[-1].decision, "ok")
        # 引用映射能还原到真实 chunk
        self.assertEqual(
            runner.events[-1].summary["citation_map"], {"1": results[0].chunk_id}
        )

    def test_model_supplied_groups_are_rejected_against_real_db(self):
        runner = self._runner(("public",))
        with self.assertRaises(InvalidToolArgs):
            runner.call("search_documents", {"query": "年假", "groups": ["hr"]})
        self.assertEqual(runner.events[0].decision, "invalid_args")
        self.assertEqual(runner.events[0].principal_tags, ("public",))


if __name__ == "__main__":
    unittest.main()
