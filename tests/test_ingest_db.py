"""需要真实 PostgreSQL 的集成测试。

默认跳过；设置 EKA_TEST_DATABASE_URL 后运行：

    EKA_TEST_DATABASE_URL=postgresql://eka:eka@127.0.0.1:5432/eka \
        .venv/bin/python -m unittest tests.test_ingest_db -v

测试会在临时 schema 里建表，结束后删除，不影响 public。
"""

from __future__ import annotations

import os
import tempfile
import unittest
import uuid
from pathlib import Path

import psycopg

from app.db import SchemaError, ensure_schema
from app.embedding import FakeEmbedder
from app.ingest import IngestParams, find_missing, delete_documents, ingest_file

URL = os.getenv("EKA_TEST_DATABASE_URL")


@unittest.skipUnless(URL, "未设置 EKA_TEST_DATABASE_URL，跳过数据库集成测试")
class IngestDbTest(unittest.TestCase):
    def setUp(self):
        self.schema = f"eka_test_{uuid.uuid4().hex[:8]}"
        self.conn = psycopg.connect(URL, autocommit=True)
        self.conn.execute(f"CREATE SCHEMA {self.schema}")
        # public 里有 vector 扩展，必须留在 search_path 里
        self.conn.execute(f"SET search_path TO {self.schema}, public")
        self.params = IngestParams(
            provider="fake", model="fake-hashing-128", dim=128, chunk_size=60, chunk_overlap=10
        )
        ensure_schema(self.conn, self.params.dim)
        self.embedder = FakeEmbedder(dim=128)
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "doc.md"

    def tearDown(self):
        self.conn.execute(f"DROP SCHEMA {self.schema} CASCADE")
        self.conn.close()
        self.tmp.cleanup()

    def write(self, text: str) -> None:
        self.path.write_text(text, encoding="utf-8")

    def test_insert_then_skip(self):
        self.write("# 制度\n\n" + "年假天数按司龄计算。\n" * 8)
        first = ingest_file(self.conn, self.path, self.embedder, self.params, force=False)
        self.assertEqual(first.status, "inserted")

        second = ingest_file(self.conn, self.path, self.embedder, self.params, force=False)
        self.assertEqual(second.status, "skipped")

        force = ingest_file(self.conn, self.path, self.embedder, self.params, force=True)
        self.assertEqual(force.status, "updated")

    def test_content_change_updates_in_place(self):
        self.write("# 制度\n\n旧内容。")
        ingest_file(self.conn, self.path, self.embedder, self.params, force=False)
        self.write("# 制度\n\n新内容，长度不同，应该触发重嵌。")
        result = ingest_file(self.conn, self.path, self.embedder, self.params, force=False)
        self.assertEqual(result.status, "updated")
        docs = self.conn.execute("SELECT count(*) FROM documents").fetchone()[0]
        self.assertEqual(docs, 1)

    def test_param_change_triggers_reembed_even_without_content_change(self):
        self.write("# 制度\n\n内容保持不变。")
        ingest_file(self.conn, self.path, self.embedder, self.params, force=False)
        changed = IngestParams(
            provider="fake", model="other", dim=128, chunk_size=60, chunk_overlap=10
        )
        result = ingest_file(self.conn, self.path, self.embedder, changed, force=False)
        self.assertEqual(result.status, "updated")
        model = self.conn.execute("SELECT embedding_model FROM documents").fetchone()[0]
        self.assertEqual(model, "other")

    def test_empty_file_removes_existing_document(self):
        self.write("# 制度\n\n正文内容。")
        ingest_file(self.conn, self.path, self.embedder, self.params, force=False)
        self.write("   \n\n  ")
        result = ingest_file(self.conn, self.path, self.embedder, self.params, force=False)
        self.assertEqual(result.status, "removed")
        self.assertEqual(self.conn.execute("SELECT count(*) FROM documents").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM chunks").fetchone()[0], 0)

    def test_chunks_are_cascaded_on_delete(self):
        self.write("# 制度\n\n" + "一句话。\n" * 20)
        ingest_file(self.conn, self.path, self.embedder, self.params, force=False)
        self.assertGreater(
            self.conn.execute("SELECT count(*) FROM chunks").fetchone()[0], 0
        )
        self.conn.execute("DELETE FROM documents")
        self.assertEqual(self.conn.execute("SELECT count(*) FROM chunks").fetchone()[0], 0)

    def test_prune_helpers(self):
        self.write("# 制度\n\n正文内容。")
        result = ingest_file(self.conn, self.path, self.embedder, self.params, force=False)
        missing = find_missing(self.conn, seen=set())
        self.assertEqual(missing, [result.path])
        delete_documents(self.conn, missing)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM documents").fetchone()[0], 0)

    def test_dimension_mismatch_raises_schema_error(self):
        with self.assertRaises(SchemaError):
            ensure_schema(self.conn, 256)


if __name__ == "__main__":
    unittest.main()
