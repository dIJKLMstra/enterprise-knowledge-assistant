"""Durable task queue, user transitions and evidence access."""

from __future__ import annotations

import copy
import logging
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from .db import connect
from .reimbursement import TripDetails, visible_policy
from .task_agent import MAX_SECONDS, advance
from .tools import ToolContext

log = logging.getLogger("eka.tasks")
Description = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1600)]
Revision = Annotated[int, Field(strict=True, ge=0)]


class TaskInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    description: Description | None = None
    details: TripDetails = Field(default_factory=TripDetails)


class TaskUpdate(TaskInput):
    revision: Revision


class TaskConfirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    revision: Revision
    confirm: Annotated[bool, Field(strict=True)]


def _task(conn, task_id, principal, *, lock=False):
    sql = """SELECT id, status, revision, state FROM reimbursement_tasks
             WHERE id = %s AND owner = %s"""
    if lock:
        sql += " FOR UPDATE"
    with conn.cursor(row_factory=dict_row) as cur:
        task = cur.execute(sql, (task_id, principal.credential_id)).fetchone()
    if task is None:
        raise HTTPException(404, "任务不存在")
    return task


def _policy_is_current(conn, state, tags) -> bool:
    policy = state.get("policy")
    if policy is None:
        return True
    return visible_policy(conn, tags, lock=True) == (policy["document_id"], policy["content_hash"])


def _require_current_policy(conn, state, tags):
    if not _policy_is_current(conn, state, tags):
        raise HTTPException(409, "政策版本或访问权限已变更")


def _save(conn, task_id, status, state):
    return conn.execute(
        """UPDATE reimbursement_tasks
           SET status = %s, state = %s, revision = revision + 1, updated_at = now()
           WHERE id = %s RETURNING revision""",
        (status, Jsonb(state), task_id),
    ).fetchone()[0]


def _payload(task, evidence=None):
    state = task["state"]
    data = {"task_id": str(task["id"]), "status": task["status"], "revision": task["revision"]}
    if evidence is not None:
        for key in ("questions", "details", "draft", "receipt", "error"):
            if key in state:
                data[key] = state[key]
        data.update(evidence=evidence, steps_used=state["steps"], tokens_used=state["tokens"])
    return data


def task_router(principal_dependency, connect_dependency) -> APIRouter:
    router = APIRouter(prefix="/v1/tasks")

    @router.post("", status_code=202)
    def create(request: TaskInput, principal=Depends(principal_dependency),
               conn=Depends(connect_dependency)):
        details = request.details.model_dump(exclude_none=True)
        task = {
            "id": uuid4(), "status": "queued", "revision": 0,
            "state": {
                "details": details, "description": request.description, "input_revision": 0,
                "field_sources": {key: {"input_revision": 0} for key in details},
                "steps": 0, "tokens": 0,
            },
        }
        conn.execute(
            "INSERT INTO reimbursement_tasks (id, owner, status, state) VALUES (%s, %s, %s, %s)",
            (task["id"], principal.credential_id, task["status"], Jsonb(task["state"])),
        )
        conn.commit()
        return _payload(task)

    @router.get("/{task_id}")
    def get(task_id: UUID, principal=Depends(principal_dependency), conn=Depends(connect_dependency)):
        task = _task(conn, task_id, principal)
        _require_current_policy(conn, task["state"], principal.tags)
        # A worker may commit after the task row was read. Return evidence for the
        # same revision, even when reads use PostgreSQL's default READ COMMITTED.
        evidence = [
            {"step": step, "created_at": at.isoformat(), **value}
            for step, at, value in conn.execute(
                """SELECT step, created_at, evidence FROM reimbursement_steps
                   WHERE task_id = %s AND task_revision <= %s ORDER BY step""",
                (task_id, task["revision"]),
            )
        ]
        return _payload(task, evidence)

    @router.post("/{task_id}/input", status_code=202)
    def provide_input(task_id: UUID, request: TaskUpdate, principal=Depends(principal_dependency),
                      conn=Depends(connect_dependency)):
        task = _task(conn, task_id, principal, lock=True)
        state = task["state"]
        _require_current_policy(conn, state, principal.tags)
        if (task["status"] not in {"needs_input", "awaiting_confirmation"}
                or request.revision != task["revision"]):
            raise HTTPException(409, "当前任务版本无法修改行程")
        patch = request.details.model_dump(exclude_none=True)
        if not patch and (request.description is None or task["status"] == "awaiting_confirmation"):
            raise HTTPException(422, "请补充行程信息")
        try:
            details = TripDetails.model_validate(state["details"] | patch)
        except ValidationError as exc:
            raise HTTPException(422, "补充信息与已有行程不一致") from exc
        revision = task["revision"] + 1
        state["field_sources"].update({key: {"input_revision": revision} for key in patch})
        state.update(details=details.model_dump(exclude_none=True), description=request.description,
                     description_used=False, input_revision=revision)
        for key in ("questions", "budget", "budget_step", "draft", "draft_step"):
            state.pop(key, None)
        task.update(status="queued", revision=_save(conn, task_id, "queued", state))
        conn.commit()
        return _payload(task)

    @router.post("/{task_id}/confirm", status_code=202)
    def confirm(task_id: UUID, request: TaskConfirmation, principal=Depends(principal_dependency),
                conn=Depends(connect_dependency)):
        task = _task(conn, task_id, principal, lock=True)
        state = task["state"]
        _require_current_policy(conn, state, principal.tags)
        if not request.confirm:
            raise HTTPException(422, "提交需要明确确认")
        if state.get("approved_revision") == request.revision:
            return _payload(task)
        if task["status"] != "awaiting_confirmation" or request.revision != task["revision"]:
            raise HTTPException(409, "草稿版本已变更或任务尚未生成草稿")
        state["approved_revision"] = request.revision
        task.update(status="queued", revision=_save(conn, task_id, "queued", state))
        conn.commit()
        return _payload(task)

    return router


def process_next(conn, principals, embedder, generator) -> bool:
    """Claim a task. The task row, evidence, and mock receipt commit together."""
    with conn.transaction():
        conn.execute("SELECT set_config('statement_timeout', %s, true)", (str(MAX_SECONDS * 1000),))
        with conn.cursor(row_factory=dict_row) as cur:
            task = cur.execute(
                """SELECT id, owner, revision, state FROM reimbursement_tasks
                   WHERE status = 'queued' ORDER BY updated_at, id LIMIT 1
                   FOR UPDATE SKIP LOCKED"""
            ).fetchone()
        if task is None:
            return False
        task_id = task["id"]
        state = copy.deepcopy(task["state"])
        principal = principals.get(task["owner"])

        def append_step(step, evidence):
            conn.execute(
                """INSERT INTO reimbursement_steps (task_id, step, task_revision, evidence)
                   VALUES (%s, %s, %s, %s)""",
                (task_id, step, task["revision"] + 1,
                 Jsonb(evidence | {"principal_tags": list(principal.tags)})),
            )

        try:
            with conn.transaction():
                # Keep the policy row locked while committing any continuation,
                # especially the submission authorized against that exact version.
                if principal is None or not _policy_is_current(conn, state, principal.tags):
                    state["error"] = "policy_unavailable"
                    status = "failed"
                else:
                    ctx = ToolContext(conn, embedder, principal.tags, generator)
                    status = advance(ctx, task_id, state, append_step)
                    if not _policy_is_current(conn, state, principal.tags):
                        state["error"] = "policy_unavailable"
                        status = "failed"
                _save(conn, task_id, status, state)
        except Exception:
            log.exception("任务执行失败 %s", task_id)
            _save(conn, task_id, "failed", task["state"] | {"error": "worker_error"})
        return True


def worker(stop, database_url, principals, embedder, generator):
    principals = {principal.credential_id: principal for principal in principals.values()}
    while not stop.is_set():
        try:
            with connect(database_url, connect_timeout=3) as conn:
                worked = process_next(conn, principals, embedder, generator)
            if worked:
                continue
        except Exception:
            log.exception("任务队列不可用")
            stop.wait(2)
        stop.wait(0.5)
