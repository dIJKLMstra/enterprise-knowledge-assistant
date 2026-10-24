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

    # ---------- ACL ----------

    def _acl_of(self, path: str = None) -> list[str]:
        row = self.conn.execute(
            "SELECT acl_tags FROM documents WHERE source_path = %s", (path or str(self.path.resolve()),)
        ).fetchone()
        return list(row[0]) if row else None

    def test_default_acl_is_public(self):
        self.write("# 制度\n\n正文内容。")
        ingest_file(self.conn, self.path, self.embedder, self.params, force=False)
        self.assertEqual(self._acl_of(), ["public"])

    def test_cli_default_acl_is_applied(self):
        self.write("# 制度\n\n正文内容。")
        ingest_file(
            self.conn, self.path, self.embedder, self.params, force=False,
            default_acl=("finance",),
        )
        self.assertEqual(self._acl_of(), ["finance"])

    def test_frontmatter_acl_wins_over_default(self):
        self.write("---\nacl: hr, legal\n---\n# 制度\n\n正文内容。")
        ingest_file(
            self.conn, self.path, self.embedder, self.params, force=False,
            default_acl=("public",),
        )
        self.assertEqual(self._acl_of(), ["hr", "legal"])

    def test_frontmatter_is_stripped_from_chunk_content(self):
        # frontmatter 不能进入 chunk，否则会污染向量与引用上下文
        self.write("---\nacl: hr\n---\n# 制度\n\n正文内容。")
        ingest_file(self.conn, self.path, self.embedder, self.params, force=False)
        contents = " ".join(
            row[0] for row in self.conn.execute("SELECT content FROM chunks").fetchall()
        )
        self.assertNotIn("acl:", contents)
        self.assertIn("正文内容", contents)

    def test_empty_acl_means_sealed(self):
        # 显式写 acl: 但值为空 = 封存，不是退回 public
        self.write("---\nacl:\n---\n# 制度\n\n正文内容。")
        ingest_file(self.conn, self.path, self.embedder, self.params, force=False)
        self.assertEqual(self._acl_of(), [])

    def test_acl_change_updates_without_reembedding(self):
        """ACL 变了但内容不变：只更新权限，不重建向量。

        这是与 max_seq_length 的对照：后者影响向量所以必须重嵌，
        ACL 不影响向量所以重嵌就是白烧。用 chunk 行 id 证明没重建。
        """
        self.write("# 制度\n\n正文内容。")
        ingest_file(
            self.conn, self.path, self.embedder, self.params, force=False,
            default_acl=("public",),
        )
        before = self.conn.execute("SELECT id FROM chunks ORDER BY id").fetchall()

        result = ingest_file(
            self.conn, self.path, self.embedder, self.params, force=False,
            default_acl=("hr",),
        )
        self.assertEqual(result.status, "acl")
        self.assertEqual(self._acl_of(), ["hr"])
        after = self.conn.execute("SELECT id FROM chunks ORDER BY id").fetchall()
        self.assertEqual(before, after, "ACL 变更不应删除重建 chunk")

    def test_acl_unchanged_is_skipped(self):
        self.write("# 制度\n\n正文内容。")
        for _ in range(2):
            result = ingest_file(
                self.conn, self.path, self.embedder, self.params, force=False,
                default_acl=("hr",),
            )
        self.assertEqual(result.status, "skipped")


if __name__ == "__main__":
    unittest.main()
