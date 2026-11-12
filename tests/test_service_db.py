"""服务层落库：审计轨迹写进去了吗、能读回来吗、失败也留痕吗。

需要真库（与 tests/test_retrieve_db.py 同一套开关）：

    EKA_TEST_DATABASE_URL=postgresql://eka:eka@127.0.0.1:5432/eka \
        .venv/bin/python -m unittest tests.test_service_db
"""

from __future__ import annotations

import os
import unittest
import uuid

import psycopg

from app.audit_store import RunRecord, fetch_run, record
from app.db import connect, ensure_schema
from app.generate import Answer
from app.service import AskRequest, Deps, answer
from app.tools import AuditEvent

DB_URL = os.getenv("EKA_TEST_DATABASE_URL")
SKIP = "未设置 EKA_TEST_DATABASE_URL"


def _event(index=0, decision="ok", tool="search_documents") -> AuditEvent:
    return AuditEvent(
        call_index=index, tool=tool, model_args={"query": "q"},
        validated_args={"query": "q"}, principal_tags=("public",),
        decision=decision, reason="测试", summary={"chunk_ids": [1]}, elapsed_ms=1.5,
    )


@unittest.skipUnless(DB_URL, SKIP)
class AuditStoreTest(unittest.TestCase):
    def setUp(self):
        self.conn = connect(DB_URL)
        ensure_schema(self.conn, 1024, with_index=False)

    def tearDown(self):
        self.conn.close()

    def test_roundtrip(self):
        rid = uuid.uuid4().hex
        run_id = record(
            self.conn,
            RunRecord(
                request_id=rid, principal_name="token:test", principal_tags=("public",),
                question="密码多久换一次", status="ok", latency_ms=1234.5,
                answer_text="每 180 天 [1]。", model="fake", prompt_tokens=10,
                completion_tokens=5, cited_chunk_ids=(3,),
            ),
            [_event(0), _event(1, "ok", "answer_with_citations")],
        )
        self.assertIsInstance(run_id, int)

        fetched = fetch_run(self.conn, rid)
        self.assertIsNotNone(fetched)
        self.assertEqual(fetched["status"], "ok")
        self.assertEqual(fetched["principal_tags"], ["public"])
        self.assertEqual(len(fetched["events"]), 2)
        self.assertEqual(fetched["events"][1]["tool"], "answer_with_citations")
        self.assertEqual(fetched["cited_chunk_ids"], [3])

    def test_answer_text_not_persisted_by_default(self):
        """默认只存 sha256：答案可能复述员工制度，落盘等于再复制一份。"""
        rid = uuid.uuid4().hex
        record(
            self.conn,
            RunRecord(
                request_id=rid, principal_name="t", principal_tags=("public",),
                question="q", status="ok", latency_ms=1.0,
                answer_text="含敏感内容的答案",
            ),
            [],
        )
        fetched = fetch_run(self.conn, rid)
        self.assertIsNone(fetched["answer_text"])
        self.assertIsNotNone(fetched["answer_sha256"])
        self.assertEqual(fetched["answer_chars"], len("含敏感内容的答案"))

    def test_error_run_keeps_events(self):
        """失败的那次必须留痕 —— 它才是最需要审计的一次。"""
        rid = uuid.uuid4().hex
        record(
            self.conn,
            RunRecord(
                request_id=rid, principal_name="t", principal_tags=("public",),
                question="q", status="error", latency_ms=2.0,
                error_message="search_documents 失败: 库挂了",
            ),
            [_event(0, "error")],
        )
        fetched = fetch_run(self.conn, rid)
        self.assertEqual(fetched["status"], "error")
        self.assertIn("库挂了", fetched["error_message"])
        self.assertEqual(fetched["events"][0]["decision"], "error")

    def test_request_id_is_unique(self):
        rid = uuid.uuid4().hex
        rec = RunRecord(
            request_id=rid, principal_name="t", principal_tags=("public",),
            question="q", status="ok", latency_ms=1.0,
        )
        record(self.conn, rec, [])
        with self.assertRaises(psycopg.errors.UniqueViolation):
            record(self.conn, rec, [])
        self.conn.rollback()

    def test_survives_caller_rollback(self):
        """审计必须挺过调用方的 rollback。

        服务层在同一条连接上做过只读检索（已开隐式事务），写完审计后为了清掉
        检索事务会 rollback。如果 record 用了 savepoint 而非真事务，审计会被
        一起回滚 —— 症状是 /v1/ask 返回 200 但 /v1/traces 404。
        """
        rid = uuid.uuid4().hex
        # 制造一个未提交的隐式事务，模拟检索刚跑过
        self.conn.execute("SELECT 1")
        record(
            self.conn,
            RunRecord(
                request_id=rid, principal_name="t", principal_tags=("public",),
                question="q", status="ok", latency_ms=1.0,
            ),
            [_event()],
        )
        self.conn.rollback()  # 服务层 finally 里就是这么做的
        self.assertIsNotNone(fetch_run(self.conn, rid), "审计被 rollback 回滚了")

    def test_unknown_request_returns_none(self):
        self.assertIsNone(fetch_run(self.conn, uuid.uuid4().hex))


class _FakeEmbedder:
    dim = 1024

    def embed(self, texts):
        raise AssertionError("这个用例不该走到 embedding")


@unittest.skipUnless(DB_URL, SKIP)
class ServiceAnswerTest(unittest.TestCase):
    """service.answer 的整体行为：成功时落 ok，失败时落 error 再抛出。"""

    def setUp(self):
        self.conn = connect(DB_URL)
        ensure_schema(self.conn, 1024, with_index=False)

    def tearDown(self):
        self.conn.close()

    def test_orchestration_failure_is_recorded_then_raised(self):
        from app.orchestrator import OrchestrationError
        from app.identity import Principal

        deps = Deps(conn=self.conn, embedder=_FakeEmbedder(), generator=None)
        principal = Principal(name="t", tags=("public",))
        with self.assertRaises(OrchestrationError):
            # embedder 会炸 → retrieve 抛错 → 工具层记 error → 编排抛 OrchestrationError
            answer(deps, principal, AskRequest(question="任意问题"))

        row = self.conn.execute(
            "SELECT status, error_message FROM audit_runs WHERE principal_name='t' "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.assertIsNotNone(row, "编排失败也必须写一条 audit_run")
        self.assertEqual(row[0], "error")
        self.assertTrue(row[1])


if __name__ == "__main__":
    unittest.main()
