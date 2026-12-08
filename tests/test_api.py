"""HTTP 层：凭据、请求体白名单、轨迹隔离。

不起真实 ASGI 服务器，也不加载 embedding 模型：直接往 `_STATE` 里塞假依赖。
这样测的正好是路由层该负责的事 —— 认证、参数校验、错误码 —— 而不是模型行为。
"""

from __future__ import annotations

import json
import unittest
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from app.generate import Answer, Citation
from app.identity import Principal, parse_principals_env
from app.main import app
from app.retrieve import RetrievedChunk
from app.service import AnswerResult
from app.tools import AuditEvent

TABLE = parse_principals_env("tok-hr=public,hr;tok-fin=finance", debug_tokens="tok-hr")


def _chunk() -> RetrievedChunk:
    return RetrievedChunk(
        chunk_id=7, document_id=1, source_path="data/samples/it-security.md",
        title="安全", chunk_index=0, content="密码每 180 天更换", score=0.81,
        acl_tags=("public",),
    )


def _result(request_id="abc12345") -> AnswerResult:
    chunk = _chunk()
    answer = Answer(
        text="密码每 180 天更换一次 [1]。",
        citations=[Citation(index=1, chunk=chunk)],
        cited_indexes=[1], model="fake", prompt_tokens=11, completion_tokens=7,
    )
    event = AuditEvent(
        call_index=0, tool="search_documents", model_args={"query": "q"},
        validated_args={"query": "q"}, principal_tags=("public", "hr"),
        decision="ok", reason="执行完成",
    )
    return AnswerResult(
        request_id=request_id, answer=answer, chunks=(chunk,),
        events=(event,), latency_ms=123.4,
    )


class _Client:
    """填好 _STATE 的 TestClient。不进入 `with`，所以不会触发 lifespan 加载模型。"""

    def __enter__(self):
        # 连接层也替掉：路由会在 _deps() 里 connect，不替就会真去连库。
        self._conn_patch = patch("app.main.connect", return_value=Mock())
        self._conn_patch.start()
        self._patch = patch.dict(
            "app.main._STATE",
            {
                "principals": TABLE,
                "embedder": object(),
                "generator": object(),
                "settings": type("S", (), {"database_url": "postgresql://x", "embedding_model": "fake"})(),
            },
            clear=True,
        )
        self._patch.start()
        self.client = TestClient(app)
        return self.client

    def __exit__(self, *exc):
        self._patch.stop()
        self._conn_patch.stop()
        return False


class AuthTest(unittest.TestCase):
    def test_missing_credential_is_401(self):
        with _Client() as c:
            r = c.post("/v1/ask", json={"question": "密码多久换一次"})
        self.assertEqual(r.status_code, 401)

    def test_bad_credential_is_401(self):
        with _Client() as c:
            r = c.post("/v1/ask", json={"question": "x"},
                       headers={"Authorization": "Bearer nope"})
        self.assertEqual(r.status_code, 401)

    def test_401_detail_does_not_distinguish_causes(self):
        # 区分「不存在」和「格式错」会给探测者线索
        with _Client() as c:
            a = c.post("/v1/ask", json={"question": "x"})
            b = c.post("/v1/ask", json={"question": "x"},
                       headers={"Authorization": "Basic tok-hr"})
        self.assertEqual(a.json()["detail"], b.json()["detail"])


class BodyWhitelistTest(unittest.TestCase):
    """最要紧的四条：身份不能从请求体来。"""

    def test_groups_in_body_is_rejected(self):
        with _Client() as c:
            r = c.post("/v1/ask",
                       json={"question": "员工年假怎么算", "groups": ["hr"]},
                       headers={"Authorization": "Bearer tok-hr"})
        self.assertEqual(r.status_code, 422)

    def test_principal_tags_in_body_is_rejected(self):
        with _Client() as c:
            r = c.post("/v1/ask",
                       json={"question": "x", "principal_tags": ["finance"]},
                       headers={"Authorization": "Bearer tok-hr"})
        self.assertEqual(r.status_code, 422)

    def test_acl_in_body_is_rejected(self):
        with _Client() as c:
            r = c.post("/v1/ask", json={"question": "x", "acl": "finance"},
                       headers={"Authorization": "Bearer tok-hr"})
        self.assertEqual(r.status_code, 422)

    def test_top_k_upper_bound(self):
        with _Client() as c:
            r = c.post("/v1/ask", json={"question": "x", "top_k": 100},
                       headers={"Authorization": "Bearer tok-hr"})
        self.assertEqual(r.status_code, 422)

    def test_empty_question_rejected(self):
        with _Client() as c:
            r = c.post("/v1/ask", json={"question": ""},
                       headers={"Authorization": "Bearer tok-hr"})
        self.assertEqual(r.status_code, 422)


class AskContractTest(unittest.TestCase):
    def test_regular_user_cannot_enable_trace_by_requesting_stream(self):
        headers = {"Authorization": "Bearer tok-fin", "Accept": "application/x-ndjson"}
        with _Client() as client, patch("app.main.answer", return_value=_result()):
            reply = client.post("/v1/ask", json={"question": "q"}, headers=headers)
            self.assertEqual(reply.json()["trace"], [])
            with patch("app.main.fetch_run") as fetch:
                self.assertEqual(client.get("/v1/traces/abc12345", headers=headers).status_code, 403)
                fetch.assert_not_called()

    def test_debugger_live_fixed_steps_are_real_and_exclude_raw_payloads(self):
        from app.service import answer as ask
        headers = {"Authorization": "Bearer tok-hr", "Accept": "application/x-ndjson"}
        with _Client() as client, patch.dict("app.main._STATE", {"generator": None}), \
                patch("app.main.answer", wraps=ask), patch("app.service.record"), \
                patch("app.tools.retrieve", return_value=[_chunk()]) as retrieve:
            response = client.post("/v1/ask", json={"question": "检索词"}, headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertIn("application/x-ndjson", response.headers["content-type"])
        events = [json.loads(line) for line in response.iter_lines() if line]
        self.assertEqual([e["type"] for e in events], ["start", "step", "step", "step", "step", "answer"])
        self.assertEqual(events[1]["query"], "检索词")
        self.assertEqual(events[2]["sources"], [{"file": "it-security.md", "segment": 1, "source_location": None}])
        self.assertFalse(events[4]["generated"])
        self.assertEqual(events[4]["citations"], 1)
        self.assertNotIn("密码每 180", json.dumps(events[:-1], ensure_ascii=False))
        self.assertEqual(retrieve.call_args.kwargs["principal_tags"], ("public", "hr"))

    def test_failed_search_stream_reports_its_step_before_stopping(self):
        headers = {"Authorization": "Bearer tok-hr", "Accept": "application/x-ndjson"}
        with _Client() as client, patch("app.service.record"), \
                patch("app.tools.retrieve", side_effect=RuntimeError("private backend detail")):
            response = client.post("/v1/ask", json={"question": "会议室"}, headers=headers)
        events = [json.loads(line) for line in response.iter_lines() if line]
        self.assertEqual([e["type"] for e in events], ["start", "step", "step", "error"])
        self.assertEqual(events[1]["index"], events[2]["index"])
        self.assertEqual((events[2]["tool"], events[2]["state"]), ("search_documents", "error"))
        self.assertTrue(events[-1]["request_id"])
        self.assertNotIn("private backend detail", response.text)

    def test_debug_stream_can_stop_before_first_tool(self):
        from app.orchestrator import OrchestrationError
        error = OrchestrationError("private provider detail", events=(), stop_reason="model_unavailable")
        error.request_id = "abc12345"
        with _Client() as client, patch("app.main.answer", side_effect=error):
            response = client.post("/v1/ask", json={"question": "q", "mode": "loop"},
                                   headers={"Authorization": "Bearer tok-hr", "Accept": "application/x-ndjson"})
        events = [json.loads(line) for line in response.iter_lines() if line]
        self.assertEqual([e["type"] for e in events], ["start", "error"])
        self.assertEqual(events[-1]["stop_reason"], "model_unavailable")
        self.assertNotIn("private provider detail", response.text)

    def test_question_page_and_assets(self):
        with _Client() as client:
            page = client.get("/")
            self.assertEqual(page.status_code, 200)
            self.assertIn('id="question"', page.text)
            for url in ("/assets/ask.css", "/assets/ask.js"):
                self.assertEqual(client.get(url).status_code, 200)

    def test_citation_reads_the_exact_text_with_current_credentials(self):
        chunk = _chunk()
        with _Client() as client, patch("app.main.answer", return_value=_result()):
            headers = {"Authorization": "Bearer tok-hr"}
            citation = client.post("/v1/ask", json={"question": "密码多久换一次"},
                                   headers=headers).json()["citations"][0]
            url = citation["source_url"]
            self.assertEqual(client.get(url).status_code, 401)
            with patch("app.main.connect") as connect:
                query = connect.return_value.execute
                query.return_value.fetchone.return_value = (chunk.source_path, chunk.title, chunk.content, None, None, None, None, None)
                response = client.get(url, headers=headers)
                self.assertEqual(response.status_code, 200)
                self.assertIn("no-store", response.headers["cache-control"])
                self.assertEqual(response.json()["content"], chunk.content)
                self.assertEqual(query.call_args.args[1][1], ["public", "hr"])
                query.return_value.fetchone.return_value = (chunk.source_path, chunk.title, "更新版条款", None, None, None, None, None)
                self.assertEqual(client.get(url, headers=headers).status_code, 404)

    def test_happy_path_shape(self):
        with _Client() as c, patch("app.main.answer", return_value=_result()) as fake:
            r = c.post("/v1/ask", json={"question": "密码多久换一次"},
                       headers={"Authorization": "Bearer tok-hr"})
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(r.headers["X-Request-Id"], "abc12345")
        self.assertEqual(body["request_id"], "abc12345")
        self.assertIn("180", body["answer"])
        self.assertEqual(body["citations"][0]["source"], "it-security.md")
        # 内部主键不外泄
        self.assertNotIn("chunk_id", body["citations"][0])
        self.assertEqual(body["trace"][0]["tool"], "search_documents")
        # 身份以凭据为准，不是请求体
        self.assertEqual(fake.call_args.args[1].tags, ("public", "hr"))

    def test_finance_token_maps_to_finance(self):
        with _Client() as c, patch("app.main.answer", return_value=_result()) as fake:
            c.post("/v1/ask", json={"question": "住宿标准"},
                   headers={"Authorization": "Bearer tok-fin"})
        self.assertEqual(fake.call_args.args[1].tags, ("finance",))


class TraceIsolationTest(unittest.TestCase):
    def _run(self, tags=("public", "hr")):
        return {
            "request_id": "abc12345", "principal_tags": list(tags),
            "credential_id": TABLE["tok-hr"].credential_id,
            "question": "q", "status": "ok", "events": [],
        }

    def test_owner_can_read(self):
        with _Client() as c, patch("app.main.fetch_run", return_value=self._run()):
            r = c.get("/v1/traces/abc12345", headers={"Authorization": "Bearer tok-hr"})
        self.assertEqual(r.status_code, 200)

    def test_other_principal_is_forbidden_not_missing(self):
        # 403 而不是 404：轨迹存在，只是不给看。404 会让运维以为记录丢了。
        with _Client() as c, patch("app.main.fetch_run", return_value=self._run()):
            r = c.get("/v1/traces/abc12345", headers={"Authorization": "Bearer tok-fin"})
        self.assertEqual(r.status_code, 403)

    def test_unknown_trace_is_404(self):
        with _Client() as c, patch("app.main.fetch_run", return_value=None):
            r = c.get("/v1/traces/deadbeef", headers={"Authorization": "Bearer tok-hr"})
        self.assertEqual(r.status_code, 404)

    def test_trace_requires_credential(self):
        with _Client() as c:
            r = c.get("/v1/traces/abc12345")
        self.assertEqual(r.status_code, 401)


class HealthTest(unittest.TestCase):
    def test_health_reports_shape(self):
        with _Client() as c:
            r = c.get("/health")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "ok")

    def test_health_is_503_when_db_down(self):
        with _Client() as c:
            with patch("app.main.connect", side_effect=RuntimeError("down")):
                r = c.get("/health")
        self.assertEqual(r.status_code, 503)


class LoopHttpContractTest(unittest.TestCase):
    def test_default_mode_and_loop_mode_use_same_identity(self):
        for mode in (None, "loop"):
            body = {"question": "q"}
            if mode:
                body["mode"] = mode
            with self.subTest(mode=mode), _Client() as client, \
                    patch("app.main.answer", return_value=_result()) as business:
                response = client.post("/v1/ask", json=body,
                                       headers={"Authorization": "Bearer tok-hr"})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(business.call_args.args[2].mode, mode or "fixed")
                self.assertEqual(business.call_args.args[1].credential_id, TABLE["tok-hr"].credential_id)

    def test_unknown_mode_and_client_budget_overrides_are_rejected(self):
        for fields in ({"mode": "auto"}, {"mode": "loop", "max_steps": 999},
                       {"mode": "loop", "groups": ["finance"]}):
            with self.subTest(fields=fields), _Client() as client, patch("app.main.answer") as business:
                response = client.post("/v1/ask", json={"question": "q", **fields},
                                       headers={"Authorization": "Bearer tok-hr"})
                self.assertEqual(response.status_code, 422)
                business.assert_not_called()

    def test_loop_requires_authentication(self):
        with _Client() as client, patch("app.main.answer") as business:
            response = client.post("/v1/ask", json={"question": "q", "mode": "loop"})
            self.assertEqual(response.status_code, 401)
            business.assert_not_called()

    def test_stop_response_has_request_id_and_stable_code(self):
        from app.orchestrator import OrchestrationError
        for reason, status in (("timeout", 504), ("loop_busy", 503), ("model_unavailable", 503),
                               ("evidence_changed", 409), ("step_limit", 502)):
            error = OrchestrationError("private provider body", events=(), stop_reason=reason)
            error.request_id = "abcdefgh"
            with self.subTest(reason=reason), _Client() as client, \
                    patch("app.main.answer", side_effect=error):
                response = client.post("/v1/ask", json={"question": "q", "mode": "loop"},
                                       headers={"Authorization": "Bearer tok-hr"})
                self.assertEqual(response.status_code, status)
                self.assertEqual(response.headers["X-Request-Id"], "abcdefgh")
                self.assertEqual(response.json()["detail"]["stop_reason"], reason)
                self.assertNotIn("private provider body", response.text)


class DisconnectHandlingTest(unittest.IsolatedAsyncioTestCase):
    async def test_disconnect_signals_worker_and_waits_for_cleanup(self):
        import threading
        from unittest.mock import AsyncMock
        from app.main import _answer_while_connected
        from app.orchestrator import OrchestrationError
        from app.service import AskRequest
        cleaned_up = threading.Event()

        def execute(request, principal, cancelled):
            try:
                if not cancelled.wait(2):
                    raise AssertionError("disconnect never propagated")
                raise OrchestrationError("cancelled", events=(), stop_reason="cancelled")
            finally:
                cleaned_up.set()

        http_request = Mock()
        http_request.is_disconnected = AsyncMock(return_value=True)
        with patch("app.main._execute_answer", side_effect=execute):
            with self.assertRaises(OrchestrationError) as caught:
                await _answer_while_connected(AskRequest(question="q", mode="loop"),
                                             TABLE["tok-hr"], http_request)
        self.assertEqual(caught.exception.stop_reason, "cancelled")
        self.assertTrue(cleaned_up.is_set())


if __name__ == "__main__":
    unittest.main()
