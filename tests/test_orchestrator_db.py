"""固定序列编排的端到端验证：真 pgvector + 真检索，默认跳过。

    EKA_TEST_DATABASE_URL=postgresql://eka:eka@127.0.0.1:5432/eka \
        .venv/bin/python -m unittest tests.test_orchestrator_db -v

要回答的问题：编排走完两步之后，**回答引用的 chunk 是否都来自这次检索**，
以及轨迹里的 `search.chunk_ids` 与 `answer.citation_map` 能不能对上。
单测用假 retrieve 证明了调用顺序；这里证明真 ACL 下顺序产生的数据是闭合的。
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
import uuid
from pathlib import Path

import psycopg

from app.db import ensure_schema
from app.embedding import FakeEmbedder
from app.ingest import IngestParams, ingest_file
from app.orchestrator import FIXED_SEQUENCE, run_fixed_sequence
from app.tools import ToolContext

URL = os.getenv("EKA_TEST_DATABASE_URL")
DIM = 128


@unittest.skipUnless(URL, "未设置 EKA_TEST_DATABASE_URL，跳过数据库集成测试")
class FixedSequenceDbTest(unittest.TestCase):
    def setUp(self):
        self.schema = f"eka_orch_{uuid.uuid4().hex[:8]}"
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

    def _ctx(self, principal) -> ToolContext:
        return ToolContext(
            conn=self.conn,
            embedder=self.embedder,
            principal_tags=principal,
            generator=None,
        )

    def _names(self, chunks) -> set[str]:
        return {Path(item.source_path).name for item in chunks}

    def test_public_run_is_two_steps_and_never_touches_hr_doc(self):
        result = run_fixed_sequence(self._ctx(("public",)), "住宿标准是多少", top_k=5)

        self.assertEqual([e.tool for e in result.events], list(FIXED_SEQUENCE))
        self.assertEqual([e.decision for e in result.events], ["ok", "ok"])
        self.assertNotIn("hr.md", self._names(result.chunks))
        # 先确认非空，否则下面的子集与来源断言在空集上恒真（假绿）。
        # 公共文档检索不到东西恰恰是本文件要抓的回归之一。
        self.assertTrue(result.chunks, "public 身份应该能检索到 expense.md")
        self.assertTrue(result.answer.citations, "有命中的情况下应该给出引用")
        # 回答里的每个引用都必须能还原到这次检索返回的 chunk
        search_ids = set(result.events[0].summary["chunk_ids"])
        cited_ids = set(result.events[1].summary["citation_map"].values())
        self.assertEqual(cited_ids, cited_ids & search_ids)
        self.assertEqual(
            {Path(c.chunk.source_path).name for c in result.answer.citations},
            {"expense.md"},
        )

    def test_hr_principal_reaches_hr_doc_through_orchestration(self):
        result = run_fixed_sequence(
            self._ctx(("public", "hr")), "年假没休完怎么结转", top_k=5
        )

        self.assertIn("hr.md", self._names(result.chunks))
        self.assertIn("hr", result.events[0].summary["acl_tags_seen"])
        self.assertTrue(result.answer.citations)
        cited_ids = set(result.events[1].summary["citation_map"].values())
        self.assertEqual(cited_ids, cited_ids & set(result.events[0].summary["chunk_ids"]))

    def test_empty_principal_runs_both_steps_and_refuses(self):
        result = run_fixed_sequence(self._ctx(()), "年假", top_k=5)

        self.assertEqual(len(result.events), 2)
        self.assertEqual(result.events[0].summary["result_count"], 0)
        self.assertEqual(result.events[1].summary["chunk_ids"], [])
        self.assertTrue(result.answer.refused)

    def test_trace_is_json_and_keeps_acl_evidence(self):
        result = run_fixed_sequence(self._ctx(("public",)), "住宿标准", top_k=3)
        trace = json.loads(result.trace_json())

        self.assertEqual(len(trace), 2)
        self.assertEqual(
            {tuple(item["principal_tags"]) for item in trace}, {("public",)}
        )
        self.assertEqual(trace[0]["summary"]["acl_filter"], "where-before-limit")
        self.assertEqual(trace[0]["summary"]["acl_postcheck"], "passed")
        # 不变式：回答那次的 call_index 紧跟在它依据的检索之后
        self.assertEqual(
            trace[1]["call_index"], trace[0]["summary"]["search_call_index"] + 1
        )


if __name__ == "__main__":
    unittest.main()
