"""审计轨迹持久化。

服务化之后，轨迹不能只在进程内存里活一次请求的时间 —— 出问题时最先要看的就是它。
CLI 版把轨迹打印到 stdout 就够用，服务版必须落盘。

三条设计约束：

1. **append-only**：只提供 `record()`，没有 update/delete。轨迹能被改写就不是证据。
2. **失败也要留痕**：编排抛异常时，已产生的事件照样写库，`status='error'`。
   「最需要审计的那次调用恰好没有记录」是本项目反复避免的失败模式。
3. **正文默认不入库**：只存 sha256 与前 N 个引用的 chunk id。答案可能复述员工制度
   与客户信息，落盘等于把检索内容再复制一份。需要回放时显式开 `EKA_STORE_ANSWER_TEXT`。
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass

from psycopg.types.json import Jsonb


def _store_answer_text() -> bool:
    return os.getenv("EKA_STORE_ANSWER_TEXT", "").strip() in {"1", "true", "yes"}


@dataclass(frozen=True)
class RunRecord:
    """一次问答的落库快照。字段与 `audit_runs` 一一对应。"""

    request_id: str
    principal_name: str
    principal_tags: tuple[str, ...]
    question: str
    status: str
    latency_ms: float
    credential_id: str | None = None
    error_message: str | None = None
    answer_text: str | None = None
    model: str | None = None
    refused: bool = False
    unsupported: bool = False
    cited_chunk_ids: tuple[int, ...] = ()
    prompt_tokens: int = 0
    completion_tokens: int = 0
    mode: str = "fixed"
    stop_reason: str | None = None
    budget_tokens: int = 0


def record(conn, run: RunRecord, events) -> int:
    """写一条 run 及其全部事件，返回 run_id。

    单事务：run 与 events 要么都进库，要么都不进。半个轨迹比没有轨迹更误导人。

    **先 `conn.commit()` 是必需的**，不是保险。调用方（服努层）在同一条连接上
    刚做过只读检索，psycopg 已经开了一个隐式事务。此时 `with conn.transaction()`
    会退化成 savepoint，退出时只 RELEASE 不 COMMIT；服努层随后为了清掉检索事务
    而 `rollback()`，会把刚写的审计一并回滚。

    实测症状：`POST /v1/ask` 返回 200，但 `GET /v1/traces/{id}` 404 —— 看起来
    像轨迹写丢了，实际是写对了又被抹了。检索是只读的，先提交它没有副作用。
    """
    conn.commit()

    answer_text = run.answer_text if _store_answer_text() else None
    digest = (
        hashlib.sha256(run.answer_text.encode("utf-8")).hexdigest()
        if run.answer_text is not None
        else None
    )

    with conn.transaction():
        row = conn.execute(
            """
            INSERT INTO audit_runs (
                request_id, principal_name, principal_tags, question, status,
                error_message, answer_text, answer_sha256, answer_chars, model,
                refused, unsupported, cited_chunk_ids, latency_ms,
                prompt_tokens, completion_tokens, credential_id, mode, stop_reason, budget_tokens
            ) VALUES (
                %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s,
                %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s
            ) RETURNING id
            """,
            (
                run.request_id, run.principal_name, list(run.principal_tags),
                run.question, run.status, run.error_message, answer_text, digest,
                len(run.answer_text) if run.answer_text is not None else None,
                run.model, run.refused, run.unsupported,
                list(run.cited_chunk_ids), run.latency_ms,
                run.prompt_tokens, run.completion_tokens, run.credential_id,
                run.mode, run.stop_reason, run.budget_tokens,
            ),
        ).fetchone()
        run_id = row[0]

        for event in events:
            payload = event.to_dict()
            # 事件里已有 tool/decision/reason/principal，payload 只存其余部分，
            # 避免同一份数据在表里出现两次。
            payload.pop("tool", None)
            payload.pop("decision", None)
            payload.pop("reason", None)
            payload.pop("principal_tags", None)
            payload.pop("call_index", None)
            payload.pop("elapsed_ms", None)
            conn.execute(
                """
                INSERT INTO audit_events (
                    run_id, call_index, tool, decision, reason,
                    principal_tags, payload, elapsed_ms
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    run_id, event.call_index, event.tool, event.decision, event.reason,
                    list(event.principal_tags), Jsonb(payload), event.elapsed_ms,
                ),
            )
    return run_id


def fetch_run(conn, request_id: str) -> dict | None:
    """按 request_id 取回一次问答及其事件。用于 `GET /v1/traces/{request_id}`。"""
    row = conn.execute(
        """
        SELECT id, request_id, principal_name, principal_tags, question, status,
               error_message, answer_text, answer_sha256, answer_chars, model,
               refused, unsupported, cited_chunk_ids, latency_ms,
               prompt_tokens, completion_tokens, created_at, credential_id, mode, stop_reason, budget_tokens
        FROM audit_runs WHERE request_id = %s
        """,
        (request_id,),
    ).fetchone()
    if row is None:
        return None

    columns = (
        "id", "request_id", "principal_name", "principal_tags", "question", "status",
        "error_message", "answer_text", "answer_sha256", "answer_chars", "model",
        "refused", "unsupported", "cited_chunk_ids", "latency_ms",
        "prompt_tokens", "completion_tokens", "created_at", "credential_id",
        "mode", "stop_reason", "budget_tokens",
    )
    run = dict(zip(columns, row))

    event_rows = conn.execute(
        """
        SELECT call_index, tool, decision, reason, principal_tags, payload, elapsed_ms
        FROM audit_events WHERE run_id = %s ORDER BY call_index
        """,
        (run["id"],),
    ).fetchall()
    run["events"] = [
        {
            "call_index": r[0], "tool": r[1], "decision": r[2], "reason": r[3],
            "principal_tags": list(r[4]), "summary": r[5], "elapsed_ms": r[6],
        }
        for r in event_rows
    ]
    run.pop("id", None)
    if run["created_at"] is not None:
        run["created_at"] = run["created_at"].isoformat()
    return run
