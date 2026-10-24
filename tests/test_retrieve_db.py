"""检索的集成测试：真实 pgvector，临时 schema，默认跳过。

    EKA_TEST_DATABASE_URL=postgresql://eka:eka@127.0.0.1:5432/eka \
        .venv/bin/python -m unittest tests.test_retrieve_db -v

重点不是「能查出东西」，而是两件容易回归的事：
1. 排序确实按余弦相似度，score 与顺序一致；
2. 维度不匹配时给的是可操作提示，而不是 pgvector 的原始报错。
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
from app.retrieve import RetrievalError, retrieve

URL = os.getenv("EKA_TEST_DATABASE_URL")
DIM = 128


@unittest.skipUnless(URL, "未设置 EKA_TEST_DATABASE_URL，跳过数据库集成测试")
class RetrieveDbTest(unittest.TestCase):
    def setUp(self):
        self.schema = f"eka_retr_{uuid.uuid4().hex[:8]}"
        self.conn = psycopg.connect(URL, autocommit=True)
        self.conn.execute(f"CREATE SCHEMA {self.schema}")
        # public 里有 vector 扩展，必须留在 search_path 里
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
            "# 休假制度\n\n员工入职满一年后享有带薪年假，未休完最多结转五天。\n\n"
            "## 病假\n\n病假需要二级以上医院证明。\n",
        )
        self._ingest(
            "expense.md",
            "# 报销办法\n\n出差住宿按城市分级，一线城市每晚不超过六百元。\n",
        )

    def tearDown(self):
        self.conn.execute(f"DROP SCHEMA {self.schema} CASCADE")
        self.conn.close()
        self.tmp.cleanup()

    def _ingest(self, name: str, text: str) -> None:
        path = Path(self.tmp.name) / name
        path.write_text(text, encoding="utf-8")
        ingest_file(self.conn, path, self.embedder, self.params, force=False)

    def test_returns_ranked_results(self):
        results = retrieve(self.conn, self.embedder, "年假没休完怎么结转", top_k=5)
        self.assertTrue(results)
        scores = [item.score for item in results]
        self.assertEqual(scores, sorted(scores, reverse=True))
        for item in results:
            self.assertTrue(item.source_path.endswith(".md"))
            self.assertIsInstance(item.chunk_index, int)

    def test_respects_top_k(self):
        results = retrieve(self.conn, self.embedder, "年假", top_k=2)
        self.assertLessEqual(len(results), 2)

    def test_empty_query_returns_nothing(self):
        self.assertEqual(retrieve(self.conn, self.embedder, "   ", top_k=3), [])

    def test_min_score_filters_everything_out(self):
        # 阈值高到没有任何向量能过：验证「无命中」是一条真实分支
        results = retrieve(self.conn, self.embedder, "年假", top_k=5, min_score=0.999999)
        self.assertEqual(results, [])

    def test_dimension_mismatch_gives_actionable_message(self):
        wrong = FakeEmbedder(dim=256)
        with self.assertRaises(RetrievalError) as ctx:
            retrieve(self.conn, wrong, "年假", top_k=3)
        message = str(ctx.exception)
        self.assertIn("维度", message)
        self.assertIn("--reset", message)
        self.assertIn("256", message)

    def test_ingested_document_is_searchable_after_update(self):
        self._ingest(
            "expense.md",
            "# 报销办法\n\n出差住宿按城市分级，一线城市每晚不超过八百元。\n",
        )
        results = retrieve(self.conn, self.embedder, "住宿标准", top_k=10)
        contents = " ".join(item.content for item in results)
        self.assertIn("八百", contents)
        self.assertNotIn("六百", contents)


if __name__ == "__main__":
    unittest.main()
