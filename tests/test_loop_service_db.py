"""Real SQL, HTTP identity and loop audit; only external models are scripted."""
from __future__ import annotations

import json
from base64 import b64decode
import os
import tempfile
import threading
import unittest
import uuid
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

import psycopg
from docx import Document
from psycopg.pq import TransactionStatus

from app.audit_store import fetch_run
from app.db import ensure_schema
from app.embedding import FakeEmbedder
from app.generate import Answer
from app.identity import parse_principals_env
from app.ingest import IngestParams, ingest_file
from app.knowledge_loop import run_knowledge_loop
from app.orchestrator import OrchestrationError
from app.service import AskRequest, Deps, answer
from app.tools import ToolContext
from tests.test_api import _Client

URL = os.getenv("EKA_TEST_DATABASE_URL")


@unittest.skipUnless(URL, "requires disposable PostgreSQL")
class LoopServiceDbTest(unittest.TestCase):
    def setUp(self):
        self.schema = "eka_loop_" + uuid.uuid4().hex
        self.admin = psycopg.connect(URL, autocommit=True)
        self.admin.execute(f"CREATE SCHEMA {self.schema}")
        self.admin.execute(f"SET search_path TO {self.schema}, public")
        ensure_schema(self.admin, 64, with_index=False)
        self.embedder = FakeEmbedder(dim=64)
        self.table = parse_principals_env("alice=public;bob=public;hr=hr", debug_tokens="alice;bob")
        with tempfile.TemporaryDirectory() as folder:
            for name, tags, body in (("public.md", "public", "项目 A 依赖组件 B。"),
                                     ("secret.md", "hr", "SECRET_HR_ONLY")):
                path = Path(folder) / name
                path.write_text(f"---\nacl: {tags}\n---\n# 项目记录\n{body}")
                ingest_file(self.admin, path, self.embedder,
                            IngestParams("fake", "fake-hashing", 64, 500, 80), force=False)
        self.chunk_id = self.admin.execute(
            "SELECT c.id FROM chunks c JOIN documents d ON d.id=c.document_id "
            "WHERE d.acl_tags=ARRAY['public']::text[]"
        ).fetchone()[0]
        self.calls = []

    def tearDown(self):
        self.admin.execute(f"DROP SCHEMA {self.schema} CASCADE")
        self.admin.close()

    def connect(self, *_):
        conn = psycopg.connect(URL)
        conn.execute(f"SET search_path TO {self.schema}, public")
        conn.commit()
        return conn

    def model(self, *, change_at=None, change=None, malformed=False):
        model = Mock(timeout=10, max_retries=0)

        def complete(messages, **kwargs):
            self.calls.append(messages)
            if change_at == len(self.calls):
                # This must complete while the model is running: no table SHARE lock.
                with self.connect() as writer:
                    writer.execute("SET LOCAL lock_timeout = '500ms'")
                    if change == "acl":
                        writer.execute("UPDATE documents SET acl_tags=ARRAY['hr']::text[] "
                                       "WHERE acl_tags=ARRAY['public']::text[]")
                    else:
                        writer.execute("UPDATE chunks SET content='changed' WHERE id=%s", (self.chunk_id,))
            payload = (
                {"tool": "search_documents", "args": {"query": "项目 A"}} if len(self.calls) == 1 else
                {"tool": "answer_with_citations", "args": {"chunk_ids": [self.chunk_id]}}
            )
            text = "bad JSON" if malformed else ("项目 A 依赖组件 B[1]。" if len(self.calls) == 3
                                                else json.dumps(payload, ensure_ascii=False))
            return Answer(text=text, model="scripted", prompt_tokens=30, completion_tokens=20)

        model.complete.side_effect = complete
        return model

    @contextmanager
    def client(self, model):
        with _Client() as client, patch.dict("app.main._STATE", {
            "principals": self.table, "embedder": self.embedder, "generator": model,
        }), patch("app.main.connect", side_effect=self.connect):
            yield client

    def ask(self, client):
        return client.post("/v1/ask", json={"question": "项目 A 的依赖是什么", "mode": "loop"},
                           headers={"Authorization": "Bearer alice"})

    def test_http_loop_persists_all_usage_and_isolates_same_group_credentials(self):
        with self.client(self.model()) as client:
            response = self.ask(client)
            self.assertEqual(response.status_code, 200, response.text)
            body = response.json()
            self.assertEqual(body["mode"], "loop")
            self.assertEqual(body["tokens"], {"prompt": 90, "completion": 60, "total": 150,
                                              "budget_used": 150, "complete": True})
            self.assertEqual(body["citations"][0]["source"], "public.md")
            self.assertNotIn("SECRET_HR_ONLY", json.dumps(self.calls))
            rid = response.headers["X-Request-Id"]
            for token, status in (("alice", 200), ("bob", 403)):
                trace = client.get("/v1/traces/" + rid, headers={"Authorization": "Bearer " + token})
                self.assertEqual(trace.status_code, status)
            trace = client.get("/v1/traces/" + rid, headers={"Authorization": "Bearer alice"}).json()
            self.assertEqual((trace["mode"], trace["stop_reason"], trace["budget_tokens"]),
                             ("loop", "completed", 150))
            self.assertEqual(len(trace["events"]), 2)
            self.assertNotIn("credential_id", trace)

    def test_word_citations_open_the_exact_paragraph_and_table_row(self):
        paragraph = "报销申请应在返程后五个工作日内提交。"
        row = "上海\t住宿限额每晚六百元"
        headers = {"Authorization": "Bearer hr"}
        params = IngestParams("fake", "fake-hashing", 64, 500, 80)
        with tempfile.TemporaryDirectory() as folder, self.client(None) as client:
            path = Path(folder) / "差旅报销.docx"

            def import_word(*, insert_blank):
                word = Document()
                if insert_blank:
                    word.add_paragraph()
                word.add_paragraph(paragraph)
                table = word.add_table(rows=1, cols=2)
                for cell, text in zip(table.rows[0].cells, row.split("\t")):
                    cell.text = text
                word.save(path)
                return ingest_file(self.admin, path, self.embedder, params,
                                   force=False, default_acl=("hr",)).status

            self.assertEqual(import_word(insert_blank=False), "inserted")
            self.assertEqual(import_word(insert_blank=False), "skipped")
            urls = []
            for question, location in ((paragraph, "正文第 1 段"), (row, "表 1 第 1 行")):
                response = client.post("/v1/ask", headers=headers,
                                       json={"question": question, "top_k": 1})
                self.assertEqual(response.status_code, 200, response.text)
                citation, = response.json()["citations"]
                self.assertEqual((citation["source"], citation["source_location"]), (path.name, location))
                url = citation["source_url"]
                urls.append(url)
                source = client.get(url, headers=headers).json()
                self.assertEqual((source["content"], source["source_location"]), (question, location))
                self.assertEqual(client.get(url, headers={"Authorization": "Bearer alice"}).status_code, 404)

            # Only the paragraph number changed. Its old link must not silently move.
            self.assertEqual(import_word(insert_blank=True), "updated")
            self.assertEqual(client.get(urls[0], headers=headers).status_code, 404)
            self.assertEqual(client.get(urls[1], headers=headers).status_code, 200)

    def test_pdf_citation_opens_indexed_page_with_current_permissions(self):
        from app.pdf import page_png

        data = (Path(__file__).parent / "fixtures" / "travel-limits.pdf").read_bytes()
        params = IngestParams("fake", "fake-hashing", 64, 500, 80)
        headers = {"Authorization": "Bearer hr"}
        with tempfile.TemporaryDirectory() as folder, self.client(None) as client:
            path = Path(folder) / "差旅制度.pdf"
            path.write_bytes(data)
            ingest_file(self.admin, path, self.embedder, params, force=False, default_acl=("hr",))
            path.unlink()
            question = "住宿上限为每晚六百元。"
            answer = client.post("/v1/ask", headers=headers, json={"question": question, "top_k": 1})
            self.assertEqual(answer.status_code, 200, answer.text)
            citation, = answer.json()["citations"]
            self.assertEqual(citation["source_location"], "第 3 页")
            url = citation["source_url"]
            source = client.get(url, headers=headers).json()
            self.assertEqual((source["content"], source["page_number"]), (question, 3))
            self.assertEqual(b64decode(source["page_png"]), page_png(data, 3))
            self.assertEqual(client.get(url, headers={"Authorization": "Bearer alice"}).status_code, 404)
            # Even a change that preserves the extracted text creates a new PDF revision.
            path.write_bytes(data + b"\n")
            ingest_file(self.admin, path, self.embedder, params, force=False, default_acl=("hr",))
            self.assertEqual(client.get(url, headers=headers).status_code, 404)

    def test_live_loop_stream_matches_persisted_call_order_and_usage(self):
        with self.client(self.model()) as client:
            response = client.post("/v1/ask", json={"question": "项目 A 为什么延期？", "mode": "loop"},
                                   headers={"Authorization": "Bearer alice", "Accept": "application/x-ndjson"})
            events = [json.loads(line) for line in response.iter_lines() if line]
            self.assertEqual([e["type"] for e in events], ["start", "step", "step", "step", "step", "answer"])
            answer = events[-1]["data"]
            trace = client.get("/v1/traces/" + answer["request_id"], headers={"Authorization": "Bearer alice"})
            completed = [e["tool"] for e in events if e.get("state") == "done"]
            self.assertEqual(completed, [e["tool"] for e in trace.json()["events"]])
            self.assertEqual(answer["tokens"]["total"], 150)
            self.assertTrue(events[2]["sources"])
            self.assertTrue(all(s["file"] == "public.md" for s in events[2]["sources"]))

    def test_malformed_planner_response_still_persists_usage_and_failure_id(self):
        with self.client(self.model(malformed=True)) as client:
            response = self.ask(client)
            self.assertEqual(response.status_code, 502)
            rid = response.headers["X-Request-Id"]
            self.assertEqual(response.json()["detail"]["request_id"], rid)
            with self.connect() as conn:
                run = fetch_run(conn, rid)
            self.assertEqual((run["status"], run["stop_reason"], run["budget_tokens"]),
                             ("error", "invalid_action", 50))
            self.assertEqual(run["events"], [])

    def test_acl_revocation_during_planning_blocks_answer_without_blocking_writer(self):
        with self.client(self.model(change_at=2, change="acl")) as client:
            response = self.ask(client)
            self.assertEqual(response.status_code, 409, response.text)
            self.assertEqual(response.json()["detail"]["stop_reason"], "evidence_changed")
            self.assertEqual(len(self.calls), 2, "final answer model must not be called")

    def test_content_change_during_answer_discards_stale_answer(self):
        with self.client(self.model(change_at=3, change="content")) as client:
            response = self.ask(client)
            self.assertEqual(response.status_code, 409, response.text)
            self.assertNotIn("answer", response.json())
            with self.connect() as conn:
                run = fetch_run(conn, response.headers["X-Request-Id"])
            self.assertEqual(run["stop_reason"], "evidence_changed")
            self.assertEqual(run["budget_tokens"], 150)
            self.assertIsNone(run["answer_sha256"])

    def test_cancelled_run_is_audited_and_read_transactions_end(self):
        cancelled = threading.Event()
        cancelled.set()
        with self.connect() as conn:
            with self.assertRaises(OrchestrationError) as caught:
                answer(Deps(conn, self.embedder, self.model()), self.table["alice"],
                       AskRequest(question="q", mode="loop"), cancelled=cancelled)
            self.assertIsNotNone(caught.exception.request_id)
            run = fetch_run(conn, caught.exception.request_id)
            self.assertEqual((run["status"], run["stop_reason"]), ("error", "cancelled"))
        self.assertEqual(self.calls, [])

    def test_model_calls_have_no_open_database_transaction(self):
        with self.connect() as conn:
            model = self.model()
            original = model.complete.side_effect

            def check(*args, **kwargs):
                self.assertEqual(conn.info.transaction_status, TransactionStatus.IDLE)
                return original(*args, **kwargs)

            model.complete.side_effect = check
            result = run_knowledge_loop(ToolContext(conn, self.embedder, ("public",), model), "q")
            self.assertEqual(result.usage.total_tokens, 150)
            self.assertEqual(conn.info.transaction_status, TransactionStatus.IDLE)

    def test_existing_schema_migration_is_idempotent(self):
        for column in ("mode", "stop_reason", "budget_tokens"):
            self.admin.execute(f"ALTER TABLE audit_runs DROP COLUMN {column}")
        ensure_schema(self.admin, 64, with_index=False)
        ensure_schema(self.admin, 64, with_index=False)
        with self.client(self.model()) as client:
            response = self.ask(client)
            self.assertEqual(response.status_code, 200, response.text)
