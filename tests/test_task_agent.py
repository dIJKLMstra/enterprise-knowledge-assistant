from __future__ import annotations

import json
import os
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from fastapi.testclient import TestClient
from psycopg import sql

from app.db import connect, ensure_schema
from app.embedding import FakeEmbedder
from app.generate import Answer
from app.identity import parse_principals_env
from app.ingest import IngestParams, ingest_file
from app.main import _STATE, app
from app.reimbursement import POLICY_PATH, TripDetails, calculate_budget, submit_simulated
from app.task_agent import MAX_STEPS, MAX_TOKENS, AgentLimit, RunLimits, _model_reply
from app.tasks import process_next

DB_URL = os.getenv("EKA_TEST_DATABASE_URL")
TRIP = {
    "destination": "上海", "city_tier": "first_tier", "days": 2,
    "hotel_nightly_cents": [70_000], "local_daily_cents": [18_000, 10_000],
    "meals_provided": False,
}


class AgentGuardTest(unittest.TestCase):
    def test_deadline_step_and_token_budgets(self):
        with self.assertRaisesRegex(AgentLimit, "timeout"):
            RunLimits(time.monotonic() - 1, 0, 0).before_step()
        with self.assertRaisesRegex(AgentLimit, "step_limit"):
            RunLimits(time.monotonic() + 5, MAX_STEPS, 0).before_step()
        generator = Mock()
        with self.assertRaisesRegex(AgentLimit, "token_limit"):
            _model_reply(generator, [], RunLimits(time.monotonic() + 5, 0, MAX_TOKENS))
        generator.complete.assert_not_called()

    def test_repeat_detects_reordered_arguments(self):
        limits = RunLimits(time.monotonic() + 5, 0, 0)
        limits.remember("tool", {"a": 1, "b": 2})
        with self.assertRaisesRegex(AgentLimit, "repeated_call"):
            limits.remember("tool", {"b": 2, "a": 1})

    def test_budget_caps_each_night_and_each_day(self):
        budget = calculate_budget(TripDetails(**TRIP))
        self.assertEqual(budget["total_cents"], 109_000)
        self.assertEqual(budget["lodging_excess_cents"], 10_000)
        self.assertEqual(budget["local_excess_cents"], 3_000)

    def test_meal_exception_and_six_hour_boundary(self):
        trip = TRIP | {"days": 1, "hotel_nightly_cents": [], "local_daily_cents": [0]}
        for minutes, provided, expected in [(359, False, 0), (360, False, 12000), (360, True, 0)]:
            with self.subTest(minutes=minutes, provided=provided):
                details = TripDetails(**(trip | {"meals_provided": provided}), same_day_minutes=minutes)
                self.assertEqual(calculate_budget(details)["meal_total_cents"], expected)


@unittest.skipUnless(DB_URL, "未设置 EKA_TEST_DATABASE_URL")
class ReimbursementTaskTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.schema = f"test_task_{uuid4().hex}"
        with connect(DB_URL) as conn:
            conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(cls.schema)))
        cls.addClassCleanup(cls.drop_schema)
        cls.embedder = FakeEmbedder(8)
        with cls.connection() as conn:
            ensure_schema(conn, 8, with_index=False)
            ingest_file(conn, Path(POLICY_PATH), cls.embedder,
                        IngestParams("fake", cls.embedder.model, 8, 500, 80), force=True)

    @classmethod
    def drop_schema(cls):
        with connect(DB_URL) as conn:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(cls.schema)))

    @classmethod
    def connection(cls):
        return connect(DB_URL, options=f"-c search_path={cls.schema},public")

    def setUp(self):
        table = parse_principals_env("same-owner=finance;same-colleague=finance;public-user=public")
        self.principals = {principal.credential_id: principal for principal in table.values()}
        self.enterContext(patch.dict(_STATE, {
            "principals": table, "settings": SimpleNamespace(database_url=DB_URL),
        }))
        self.enterContext(patch("app.main.connect", side_effect=lambda _: self.connection()))
        self.client = TestClient(app, headers={"Authorization": "Bearer same-owner"})

    def run_worker(self, generator=None):
        with self.connection() as conn:
            self.assertTrue(process_next(conn, self.principals, self.embedder, generator))

    def test_workflow_and_retry_roll_back_partial_submission(self):
        create = self.client.post("/v1/tasks", json={})
        self.assertEqual(create.status_code, 202)
        url = "/v1/tasks/" + create.json()["task_id"]
        self.assertEqual(self.client.get(url).json()["status"], "queued")
        self.assertEqual(self.client.post(url + "/confirm", json={"revision": 0, "confirm": True}).status_code, 409)
        self.run_worker()
        waiting = self.client.get(url).json()
        self.assertEqual(waiting["status"], "needs_input")
        self.assertIn("destination", waiting["questions"])
        self.assertEqual(self.client.get(url, headers={"Authorization": "Bearer same-colleague"}).status_code, 404)
        update = self.client.post(url + "/input", json={"revision": waiting["revision"], "details": TRIP})
        self.assertEqual(update.status_code, 202)
        self.run_worker()
        draft = self.client.get(url).json()
        self.assertEqual(draft["status"], "awaiting_confirmation")
        self.assertEqual(draft["draft"]["budget"]["total_cents"], 109_000)
        confirm = {"revision": draft["revision"], "confirm": True}
        self.assertEqual(self.client.post(url + "/confirm", json=confirm).status_code, 202)

        def fail_after_write(*args):
            submit_simulated(*args)
            raise RuntimeError("temporary submission failure")

        # Fail once after insertion, then use the real implementation.
        with patch("app.reimbursement.submit_simulated") as submit:
            def flaky(*args):
                return fail_after_write(*args) if submit.call_count == 1 else submit_simulated(*args)

            submit.side_effect = flaky
            self.run_worker()
        self.assertEqual(self.client.post(url + "/confirm", json=confirm).status_code, 202)
        result = self.client.get(url).json()
        self.assertEqual(result["status"], "submitted")
        self.assertEqual(result["receipt"]["submission_id"], create.json()["task_id"])
        self.assertEqual([event["decision"] for event in result["evidence"]][-2:], ["error", "ok"])
        self.assertEqual(result["evidence"][-1]["inputs"], [4])
        with self.connection() as conn:
            count = conn.execute("SELECT count(*) FROM reimbursement_submissions WHERE task_id = %s",
                                 (create.json()["task_id"],)).fetchone()[0]
        self.assertEqual(count, 1)

    def test_acl_filters_policy_and_revokes_existing_evidence(self):
        public = {"Authorization": "Bearer public-user"}
        created = self.client.post("/v1/tasks", json={"details": TRIP}, headers=public)
        self.run_worker()
        result = self.client.get("/v1/tasks/" + created.json()["task_id"], headers=public).json()
        self.assertEqual(result["error"], "policy_unavailable")
        self.assertEqual(result["evidence"][0]["decision"], "denied")
        self.assertNotIn("result", result["evidence"][0])

        created = self.client.post("/v1/tasks", json={"details": TRIP})
        self.run_worker()
        url = "/v1/tasks/" + created.json()["task_id"]
        draft = self.client.get(url).json()
        self.assertEqual(draft["status"], "awaiting_confirmation")
        confirm = {"revision": draft["revision"], "confirm": True}
        self.assertEqual(self.client.post(url + "/confirm", json=confirm).status_code, 202)
        with self.connection() as conn:
            conn.execute("UPDATE documents SET acl_tags = '{}' WHERE source_path = %s", (POLICY_PATH,))
        try:
            self.assertEqual(self.client.get(url).status_code, 409)
            self.run_worker()
            with self.connection() as conn:
                self.assertEqual(conn.execute(
                    "SELECT status FROM reimbursement_tasks WHERE id = %s",
                    (created.json()["task_id"],),
                ).fetchone()[0], "failed")
        finally:
            with self.connection() as conn:
                conn.execute("UPDATE documents SET acl_tags = ARRAY['finance'] WHERE source_path = %s",
                             (POLICY_PATH,))

    def test_model_can_supply_fields_but_cannot_confirm(self):
        created = self.client.post("/v1/tasks", json={
            "description": "上海，一线，2天，住宿700元，两天市内交通180元和100元，无统一供餐",
        })
        generator = SimpleNamespace(
            timeout=2, max_retries=0,
            complete=Mock(return_value=Answer(
                text=json.dumps({"action": "apply_details", "details": TRIP}),
                model="test-model", prompt_tokens=100, completion_tokens=80,
            )),
        )
        self.run_worker(generator)
        result = self.client.get("/v1/tasks/" + created.json()["task_id"]).json()
        self.assertEqual(result["status"], "awaiting_confirmation")
        self.assertEqual(result["tokens_used"], 180)
        self.assertEqual([event["tool"] for event in result["evidence"]],
                         ["read_policy", "apply_details", "calculate_budget", "draft_reimbursement"])
        self.assertEqual(result["evidence"][2]["provenance"]["field_sources"]["days"], {"step": 2})
        url = "/v1/tasks/" + created.json()["task_id"]
        old_revision = result["revision"]
        edited = self.client.post(url + "/input", json={
            "revision": old_revision, "details": {"meals_provided": True},
        })
        self.assertEqual(edited.status_code, 202)
        self.run_worker()
        draft = self.client.get(url).json()
        self.assertEqual(draft["draft"]["budget"]["meal_total_cents"], 0)
        self.assertEqual(self.client.post(url + "/confirm", json={
            "revision": old_revision, "confirm": True,
        }).status_code, 409)

    def test_service_worker_claims_queued_task(self):
        # Test the lifespan entry point as well as the directly driven worker.
        settings = SimpleNamespace(database_url=DB_URL, embedding_model="fake")
        state = {
            "settings": settings, "embedder": self.embedder,
            "principals": _STATE["principals"], "generator": None,
        }

        def startup():
            _STATE.update(state)
            return settings

        with patch("app.main._startup", side_effect=startup), patch(
            "app.tasks.connect", side_effect=lambda *args, **kwargs: self.connection(),
        ), TestClient(app, headers={"Authorization": "Bearer same-owner"}) as client:
            created = client.post("/v1/tasks", json={"details": TRIP})
            self.assertEqual(created.status_code, 202)
            url = "/v1/tasks/" + created.json()["task_id"]
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline:
                result = client.get(url).json()
                if result["status"] != "queued":
                    break
                time.sleep(0.05)
            self.assertEqual(result["status"], "awaiting_confirmation")
