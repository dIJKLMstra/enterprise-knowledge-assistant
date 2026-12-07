"""服务层：把一次 HTTP 请求变成「检索 → 生成 → 落轨迹」。

刻意不依赖 FastAPI —— 这样路由层可以薄到只剩参数解包，业务逻辑能用普通单元测试覆盖，
不需要起 ASGI 服务器。

## 身份从哪里来（这一层最要紧的一条）

`answer()` 的签名是 `(deps, principal, request)`。`principal` 是 `app.identity.Principal`，
由路由层从 `Authorization` 头解析后**注入**；`request` 是 Pydantic 模型，且
`model_config = {"extra": "forbid"}`。

两者结合的效果：请求体里写 `{"question": "...", "principal_tags": ["finance"]}` 会在
Pydantic 层直接 422，根本走不到这里。这不是"代码里记得不读"，是结构上读不到。
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .audit_store import RunRecord, record
from .generate import Answer
from .identity import Principal
from .knowledge_loop import run_knowledge_loop
from .orchestrator import ModelUsage, OrchestrationError, run_fixed_sequence
from .retrieve import RetrievedChunk
from .sources import source_url
from .tools import ToolContext


class AskRequest(BaseModel):
    """问答请求。

    `extra="forbid"` 是关键：调用方塞 `principal_tags`、`groups`、`acl` 之类的字段
    一律 422。多一道显式拒绝，比"读了但不用"更容易在代码评审里看出来。

    `top_k` 设上界：服务端不应该让调用方决定取多少块。20 与工具层的
    `MAX_TOP_K` 对齐 —— 两层用同一个数字，改的时候不会只改一半。
    """

    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=1, max_length=2000)
    top_k: int = Field(default=5, ge=1, le=20)
    mode: Literal["fixed", "loop"] = "fixed"

    @field_validator("question")
    @classmethod
    def question_without_nul(cls, value: str) -> str:
        # PostgreSQL text/JSONB cannot store NUL.
        if not value.strip() or "\x00" in value:
            raise ValueError("question 不能为空白或包含 NUL 字符")
        return value


@dataclass(frozen=True)
class Deps:
    """一次请求需要的外部依赖。由应用启动时构造一次，请求间共享。"""

    conn: Any
    embedder: Any
    generator: Any
    min_score: float = 0.0


@dataclass(frozen=True)
class AnswerResult:
    request_id: str
    answer: Answer
    chunks: tuple[RetrievedChunk, ...]
    events: tuple
    latency_ms: float
    mode: str = "fixed"
    usage: ModelUsage | None = None


def answer(deps: Deps, principal: Principal, request: AskRequest, *, cancelled=None, on_progress=None) -> AnswerResult:
    """执行所选问答模式并落审计。失败时也写一条 status='error' 的轨迹。

    不吞异常：编排失败会继续往上抛，路由层按停止原因选择 HTTP 状态码。但写轨迹在抛之前完成 ——
    「失败的那次没有记录」是审计里最糟的情况。
    """
    request_id = uuid.uuid4().hex
    started = time.perf_counter()

    ctx = ToolContext(
        conn=deps.conn,
        embedder=deps.embedder,
        principal_tags=principal.tags,
        generator=deps.generator,
        min_score=deps.min_score,
        on_progress=on_progress if principal.can_debug else None,
    )

    try:
        if request.mode == "loop":
            result = run_knowledge_loop(ctx, request.question, top_k=request.top_k, cancelled=cancelled)
        else:
            result = run_fixed_sequence(ctx, request.question, top_k=request.top_k)
    except OrchestrationError as exc:
        exc.request_id = request_id
        # A statement timeout can leave an aborted read transaction. Clear it before audit.
        deps.conn.rollback()
        elapsed = (time.perf_counter() - started) * 1000
        record(
            deps.conn,
            RunRecord(
                request_id=request_id,
                principal_name=principal.name,
                credential_id=principal.credential_id or None,
                principal_tags=principal.tags,
                question=request.question,
                status="error",
                mode=request.mode,
                stop_reason=exc.stop_reason,
                prompt_tokens=exc.usage.prompt_tokens,
                completion_tokens=exc.usage.completion_tokens,
                budget_tokens=exc.usage.budget_tokens,
                error_message=str(exc)[:2000],
                latency_ms=elapsed,
            ),
            exc.events,
        )
        raise

    usage = result.usage or ModelUsage(
        result.answer.prompt_tokens, result.answer.completion_tokens,
        result.answer.prompt_tokens + result.answer.completion_tokens,
    )
    elapsed = (time.perf_counter() - started) * 1000
    record(
        deps.conn,
        RunRecord(
            request_id=request_id,
            principal_name=principal.name,
            credential_id=principal.credential_id or None,
            principal_tags=principal.tags,
            question=request.question,
            status="ok",
            mode=request.mode,
            stop_reason="completed",
            latency_ms=elapsed,
            answer_text=result.answer.text,
            model=result.answer.model,
            refused=result.answer.refused,
            unsupported=result.answer.unsupported,
            cited_chunk_ids=tuple(c.chunk.chunk_id for c in result.answer.citations),
            prompt_tokens=usage.prompt_tokens,
            completion_tokens=usage.completion_tokens,
            budget_tokens=usage.budget_tokens,
        ),
        result.events,
    )

    return AnswerResult(
        request_id=request_id,
        answer=result.answer,
        chunks=result.chunks,
        events=result.events,
        latency_ms=elapsed,
        mode=request.mode,
        usage=usage,
    )


def to_payload(result: AnswerResult, *, include_trace: bool = False) -> dict:
    """转成 HTTP 响应体。

    引用里带 `source` 与 `chunk_index`：调用方要能自己核对「这句话出自哪一块」。
    不带 chunk_id —— 那是内部主键，重灌语料后会漂移，对外暴露没有意义。
    """
    usage = result.usage or ModelUsage(
        result.answer.prompt_tokens, result.answer.completion_tokens,
        result.answer.prompt_tokens + result.answer.completion_tokens,
    )
    return {
        "request_id": result.request_id,
        "mode": result.mode,
        "stop_reason": "completed",
        "answer": result.answer.text,
        "refused": result.answer.refused,
        "unsupported": result.answer.unsupported,
        "generated": result.answer.generated,
        "model": result.answer.model,
        "citations": [
            {
                "index": c.index,
                "source": c.chunk.source_path.rsplit("/", 1)[-1],
                "chunk_index": c.chunk.chunk_index,
                "source_url": source_url(c.chunk),
                "source_location": c.chunk.source_location,
                "score": round(c.chunk.score, 4),
            }
            for c in result.answer.citations
        ],
        "invalid_refs": list(result.answer.invalid_refs),
        "latency_ms": round(result.latency_ms, 1),
        "tokens": {
            "prompt": usage.prompt_tokens,
            "completion": usage.completion_tokens,
            "total": usage.total_tokens,
            "budget_used": usage.budget_tokens,
            "complete": usage.complete,
        },
        "trace": [
            {
                "call_index": e.call_index,
                "tool": e.tool,
                "decision": e.decision,
                "reason": e.reason,
            }
            for e in result.events
        ] if include_trace else [],
    }
