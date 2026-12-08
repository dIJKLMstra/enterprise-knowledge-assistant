"""检索的集成测试：真实 pgvector，临时 schema，默认跳过。

    EKA_TEST_DATABASE_URL=postgresql://eka:eka@127.0.0.1:5432/eka \
        .venv/bin/python -m unittest tests.test_retrieve_db -v

重点不是「能查出东西」，而是三件容易回归的事：
1. 排序确实按余弦相似度，score 与顺序一致；
2. 维度不匹配时给的是可操作提示，而不是 pgvector 的原始报错；
3. ACL 过滤发生在 SQL 的 WHERE 里、**先于 LIMIT** —— 这条最容易被无意改坏。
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
from app.sources import read_source, source_url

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

    @staticmethod
    def _names(results) -> set[str]:
        """source_path 在临时目录下是绝对路径，按文件名比较更稳。"""
        return {Path(item.source_path).name for item in results}

    def _ingest(self, name: str, text: str, *, acl=("public",)) -> None:
        path = Path(self.tmp.name) / name
        path.write_text(text, encoding="utf-8")
        ingest_file(
            self.conn, path, self.embedder, self.params, force=False, default_acl=acl
        )

    # ---------- 基础检索 ----------

    def test_source_survives_reimport_but_respects_revocation_and_text_changes(self):
        from urllib.parse import parse_qs, urlsplit

        chunk = retrieve(self.conn, self.embedder, "年假", top_k=1,
                         min_score=None, principal_tags=("hr",))[0]
        link = urlsplit(source_url(chunk))
        key, index = link.path.rsplit("/", 2)[1:]
        version = parse_qs(link.query)["version"][0]

        def read(tags):
            return read_source(self.conn, key, int(index), version, tags)

        self.assertEqual(read(("hr",))["content"], chunk.content)
        self.assertIsNone(read(("public",)))
        self.conn.execute("UPDATE documents SET acl_tags = '{}' WHERE id = %s", (chunk.document_id,))
        self.assertIsNone(read(("hr",)))
        ingest_file(self.conn, Path(chunk.source_path), self.embedder, self.params,
                    force=True, default_acl=("hr",))
        self.assertEqual(read(("hr",))["content"], chunk.content)
        self._ingest("hr.md", "# 休假制度\n\n条款已经更新。", acl=("hr",))
        self.assertIsNone(read(("hr",)))

    def test_legacy_text_link_works_until_v3_reindex(self):
        from hashlib import sha256

        path = (Path(self.tmp.name) / "hr.md").resolve()
        doc_id, content = self.conn.execute(
            "SELECT d.id, c.content FROM chunks c JOIN documents d ON c.document_id=d.id "
            "WHERE d.source_path=%s AND c.chunk_index=0", (str(path),)
        ).fetchone()
        self.conn.execute("UPDATE documents SET chunker_version=2 WHERE id=%s", (doc_id,))
        self.conn.execute("UPDATE chunks SET source_location=NULL, source_spans=NULL WHERE document_id=%s", (doc_id,))
        key = sha256(str(path).encode()).hexdigest()
        old_version = sha256(content.encode()).hexdigest()
        self.assertEqual(read_source(self.conn, key, 0, old_version, ("hr",))["content"], content)
        result = ingest_file(self.conn, path, self.embedder, self.params, force=False, default_acl=("hr",))
        self.assertEqual(result.status, "updated")
        self.assertIsNone(read_source(self.conn, key, 0, old_version, ("hr",)))

    def test_returns_ranked_results(self):
        results = retrieve(
            self.conn,
            self.embedder,
            "年假没休完怎么结转",
            top_k=5,
            principal_tags=("hr",),
        )
        self.assertTrue(results)
        scores = [item.score for item in results]
        self.assertEqual(scores, sorted(scores, reverse=True))
        for item in results:
            self.assertTrue(item.source_path.endswith(".md"))
            self.assertIsInstance(item.chunk_index, int)

    def test_respects_top_k(self):
        results = retrieve(
            self.conn, self.embedder, "年假", top_k=1, principal_tags=("hr",)
        )
        self.assertEqual(len(results), 1)

    def test_empty_query_returns_nothing(self):
        results = retrieve(
            self.conn, self.embedder, "   ", top_k=3, principal_tags=("public",)
        )
        self.assertEqual(results, [])

    def test_min_score_filters_everything_out(self):
        # 阈值高到没有任何向量能过：验证「无命中」是一条真实分支
        results = retrieve(
            self.conn,
            self.embedder,
            "年假",
            top_k=5,
            min_score=0.999999,
            principal_tags=("hr",),
        )
        self.assertEqual(results, [])

    def test_dimension_mismatch_gives_actionable_message(self):
        wrong = FakeEmbedder(dim=256)
        with self.assertRaises(RetrievalError) as ctx:
            retrieve(
                self.conn, wrong, "年假", top_k=3, principal_tags=("hr",)
            )
        message = str(ctx.exception)
        self.assertIn("维度", message)
        self.assertIn("--reset", message)
        self.assertIn("256", message)

    def test_ingested_document_is_searchable_after_update(self):
        self._ingest(
            "expense.md",
            "# 报销办法\n\n出差住宿按城市分级，一线城市每晚不超过八百元。\n",
            acl=("public",),
        )
        results = retrieve(
            self.conn, self.embedder, "住宿标准", top_k=10, principal_tags=("public",)
        )
        contents = " ".join(item.content for item in results)
        self.assertIn("八百", contents)
        self.assertNotIn("六百", contents)

    # ---------- ACL ----------

    def test_public_principal_cannot_see_hr_document(self):
        results = retrieve(
            self.conn, self.embedder, "年假没休完怎么结转", top_k=5,
            principal_tags=("public",),
        )
        self.assertNotIn("hr.md", self._names(results))

    def test_hr_principal_sees_hr_document(self):
        results = retrieve(
            self.conn, self.embedder, "年假没休完怎么结转", top_k=5,
            principal_tags=("public", "hr"),
        )
        self.assertIn("hr.md", self._names(results))

    def test_returns_acl_tags_for_diagnostics(self):
        results = retrieve(
            self.conn, self.embedder, "年假", top_k=5, principal_tags=("hr",)
        )
        hr_items = [item for item in results if Path(item.source_path).name == "hr.md"]
        self.assertTrue(hr_items)
        self.assertEqual(tuple(hr_items[0].acl_tags), ("hr",))

    def test_default_principal_is_public_only(self):
        # 显式传 None 时只给 public：不能白拿 hr 的权限。
        # （「没传」不再有默认值 —— 会在调用时就 TypeError，见下一条）
        results = retrieve(
            self.conn, self.embedder, "年假没休完怎么结转", top_k=5, principal_tags=None
        )
        self.assertNotIn("hr.md", self._names(results))

    def test_omitting_principal_is_a_type_error(self):
        # ADR 0004：principal_tags 去掉了默认值。漏传必须是一个立刻可见的 TypeError，
        # 而不是静默降级成 public-only 让人以为已经鉴过权。
        with self.assertRaises(TypeError):
            retrieve(self.conn, self.embedder, "年假", top_k=5)

    def test_empty_principal_sees_nothing(self):
        results = retrieve(
            self.conn, self.embedder, "年假", top_k=5, principal_tags=()
        )
        self.assertEqual(results, [])

    def test_document_without_acl_is_invisible_to_everyone(self):
        # fail-closed：空 acl_tags 不是「公开」，而是「封存」
        self._ingest("sealed.md", "# 封存文档\n\n这段内容谁都不该看到。\n", acl=())
        for principal in [("public",), ("hr",), ("public", "hr", "finance")]:
            with self.subTest(principal=principal):
                results = retrieve(
                    self.conn, self.embedder, "封存文档", top_k=10,
                    principal_tags=principal,
                )
                self.assertNotIn("sealed.md", self._names(results))

    def test_acl_filter_happens_before_limit(self):
        """过滤必须先于 LIMIT。

        构造：hr.md 对「年假」最相关，但它属于 hr；public 文档有 3 条。
        如果先 LIMIT 3 再过滤，public 身份会拿到「hr + 2 条 public」→ 过滤后只剩 2 条。
        正确行为是 SQL 先过滤再取 3 条，所以 public 身份应拿到 3 条 public 文档。
        """
        for index in range(3):
            self._ingest(
                f"public-{index}.md",
                f"# 公开规定 {index}\n\n年假相关的一般性说明第 {index} 条。\n",
                acl=("public",),
            )
        results = retrieve(
            self.conn, self.embedder, "年假", top_k=3, principal_tags=("public",)
        )
        self.assertEqual(len(results), 3, "过滤若在 LIMIT 之后，这里会少于 3 条")
        self.assertNotIn("hr.md", self._names(results))


if __name__ == "__main__":
    unittest.main()
