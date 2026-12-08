"""HTTP entry point for authenticated knowledge queries, traces and reimbursement tasks.

/v1/ask runs synchronous DB/model work in a worker that owns its connection. The
async route watches for disconnects and signals loop cancellation; the worker
persists its audit before closing the connection. Other synchronous endpoints
use FastAPI's thread pool. Models are initialized once during startup.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
from contextlib import asynccontextmanager
from pathlib import Path as FilePath

from fastapi import Depends, FastAPI, HTTPException, Path, Query, Request, Response
from fastapi.responses import FileResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.staticfiles import StaticFiles

from .audit_store import fetch_run
from .config import Settings
from .db import connect, ensure_schema
from .debug_stream import MEDIA_TYPE, stream_answer
from .embedding import build_embedder
from .generate import DeepSeekGenerator, GenerationError
from .identity import IdentityError, Principal, load_table, resolve
from .orchestrator import OrchestrationError
from .service import AskRequest, Deps, answer, to_payload
from .sources import read_source

from .tasks import task_router, worker

log = logging.getLogger("eka")

# 启动时构造一次，请求间共享：加载 bge-m3 要几秒、约 2GB，
# 每次请求都建会让首字延迟翻倍，内存也扛不住。
_STATE: dict[str, object] = {}


def _startup() -> Settings:
    settings = Settings.from_env()
    embedder = build_embedder(
        provider=settings.embedding_provider,
        model=settings.embedding_model,
        dim=settings.embedding_dim,
        api_key=settings.openai_api_key,
        base_url=settings.openai_base_url,
        batch_size=settings.embedding_batch_size,
        max_seq_length=settings.embedding_max_seq_length,
        device=settings.embedding_device,
    )
    _STATE["settings"] = settings
    _STATE["embedder"] = embedder

    generator = None
    if settings.deepseek_api_key:
        try:
            generator = DeepSeekGenerator(
                api_key=settings.deepseek_api_key,
                model=settings.deepseek_model,
                base_url=settings.deepseek_base_url,
            )
        except GenerationError as exc:
            # 没有生成器不是致命错误：工具层会退到抽取式回答，
            # 语义与 `app.agent --extractive` 一致。但要在日志里说清楚。
            log.warning("未启用生成模型，退到抽取式：%s", exc)
    _STATE["generator"] = generator

    # 建表（含审计表）。幂等；维度不一致会抛 SchemaError —— 让服务起不来
    # 比带病运行好，否则会在第一次检索时报「维度不匹配」。
    conn = connect(settings.database_url)
    try:
        ensure_schema(conn, embedder.dim, with_index=False)
    finally:
        conn.close()

    principals = load_table()
    _STATE["principals"] = principals
    if not principals:
        log.warning("EKA_PRINCIPALS 未配置：所有问答请求都会 401。演示时至少设一个 token。")
    return settings


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = _startup()
    log.info("启动完成：embedding=%s dim=%s", settings.embedding_model, embedder_dim())
    stop = threading.Event()
    task_worker = threading.Thread(
        target=worker,
        args=(stop, settings.database_url, _STATE["principals"], _STATE["embedder"],
              _STATE["generator"]),
        daemon=True,
        name="reimbursement-worker",
    )
    task_worker.start()
    try:
        yield
    finally:
        stop.set()
        await asyncio.to_thread(task_worker.join)
        _STATE.clear()


def embedder_dim() -> int:
    embedder = _STATE.get("embedder")
    return int(getattr(embedder, "dim", 0) or 0)


app = FastAPI(title="Enterprise Knowledge Agent", version="0.2.0", lifespan=lifespan)
WEB_DIR = FilePath(__file__).with_name("web")
app.mount("/assets", StaticFiles(directory=WEB_DIR), name="assets")


@app.get("/", include_in_schema=False)
def question_page() -> FileResponse:
    return FileResponse(WEB_DIR / "index.html")


_bearer = HTTPBearer(auto_error=False)


def _principal(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> Principal:
    """身份依赖。**唯一**的身份入口 —— 换 OIDC 时只改这里和 identity.resolve。"""
    try:
        authorization = (
            f"{credentials.scheme} {credentials.credentials}" if credentials else None
        )
        return resolve(authorization, _STATE.get("principals", {}))
    except IdentityError as exc:
        # 401 不回细节：区分「token 不存在」与「格式错」会给探测者线索。
        raise HTTPException(status_code=401, detail="身份验证失败") from exc


def _request_connection():
    conn = connect(_STATE["settings"].database_url)
    try:
        yield conn
    finally:
        conn.close()


app.include_router(task_router(_principal, _request_connection))


@app.get("/v1/sources/{source_key}/{chunk_index}")
def source_route(
    response: Response,
    source_key: str = Path(pattern=r"^[a-f0-9]{64}$"),
    chunk_index: int = Path(ge=0, le=2147483647),
    version: str = Query(pattern=r"^[a-f0-9]{64}$"),
    page: int | None = Query(default=None, ge=1),
    principal: Principal = Depends(_principal),
    conn=Depends(_request_connection),
) -> dict:
    headers = {"Cache-Control": "private, no-store"}
    passage = read_source(conn, source_key, chunk_index, version, principal.tags, page)
    if passage is None:
        raise HTTPException(404, "原文已更新、已移除或当前凭据无权查看。", headers=headers)
    response.headers.update(headers)
    return passage


def _deps() -> Deps:
    """每请求一个连接。用完在路由的 finally 里关掉。"""
    settings = _STATE["settings"]
    return Deps(
        conn=connect(settings.database_url),
        embedder=_STATE["embedder"],
        generator=_STATE.get("generator"),
        min_score=float(os.getenv("RETRIEVE_MIN_SCORE", "0") or 0),
    )


@app.get("/health")
def health() -> dict:
    """存活探针。顺带验一次库：库连不上时返回 503，编排层不该继续收流量。"""
    settings = _STATE.get("settings")
    if settings is None:
        raise HTTPException(status_code=503, detail="服务尚未完成启动")
    try:
        conn = connect(settings.database_url)
        try:
            conn.execute("SELECT 1")
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=f"数据库不可用: {exc}") from exc
    return {
        "status": "ok",
        "embedding": settings.embedding_model,
        "generator": bool(_STATE.get("generator")),
        "principals": len(_STATE.get("principals", {})),
    }


def _execute_answer(request, principal, cancelled, on_progress=None):
    # The worker owns its connection until completion, even if the client disconnects.
    deps = _deps()
    try:
        return answer(deps, principal, request, cancelled=cancelled, on_progress=on_progress)
    finally:
        try:
            deps.conn.rollback()
        finally:
            deps.conn.close()


async def _answer_while_connected(request, principal, http_request):
    cancelled = threading.Event()
    task = asyncio.create_task(asyncio.to_thread(_execute_answer, request, principal, cancelled))
    try:
        while not task.done():
            await asyncio.wait({task}, timeout=0.1)
            if not task.done() and await http_request.is_disconnected():
                cancelled.set()
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        cancelled.set()
        # Keep the worker alive until it has written the cancellation audit and closed DB.
        try:
            await asyncio.shield(task)
        except (Exception, asyncio.CancelledError):
            pass
        raise


@app.post("/v1/ask")
async def answer_route(
    request: AskRequest,
    response: Response,
    http_request: Request,
    principal: Principal = Depends(_principal),
) -> dict:
    """One authenticated endpoint for fixed and loop execution; defaults to fixed."""
    accepted = {part.strip() for part in http_request.headers.get("accept", "").split(",")}
    if principal.can_debug and MEDIA_TYPE in accepted:
        return stream_answer(request.mode, lambda cancelled, publish:
                             _execute_answer(request, principal, cancelled, publish))
    try:
        result = await _answer_while_connected(request, principal, http_request)
    except OrchestrationError as exc:
        status = {
            "timeout": 504, "loop_busy": 503, "model_busy": 503,
            "model_unavailable": 503, "evidence_changed": 409, "cancelled": 499,
        }.get(exc.stop_reason, 502)
        log.warning("问答停止 request_id=%s reason=%s", exc.request_id, exc.stop_reason)
        headers = {"X-Request-Id": exc.request_id} if exc.request_id else None
        raise HTTPException(status_code=status, detail={
            "message": "问答未完成，详情可通过 request_id 查询轨迹",
            "request_id": exc.request_id, "stop_reason": exc.stop_reason,
        }, headers=headers) from exc

    response.headers["X-Request-Id"] = result.request_id
    return to_payload(result, include_trace=principal.can_debug)


@app.get("/v1/traces/{request_id}")
def trace_route(
    request_id: str = Path(min_length=8, max_length=64),
    principal: Principal = Depends(_principal),
) -> dict:
    """取回轨迹。

    只允许发起凭据读取轨迹，以完整凭据指纹判定归属，不按组标签放行。
    旧记录没有可信的凭据归属，拒绝通过 HTTP 读取，不回退到名称或组匹配。
    """
    if not principal.can_debug:
        raise HTTPException(403, "查看执行轨迹需要调试者权限")
    deps = _deps()
    try:
        run = fetch_run(deps.conn, request_id)
    finally:
        try:
            deps.conn.rollback()
            deps.conn.close()
        except Exception:  # noqa: BLE001
            log.exception("关闭连接失败")

    if run is None:
        raise HTTPException(status_code=404, detail="轨迹不存在")
    if not principal.credential_id or run.get("credential_id") != principal.credential_id:
        # 403 而不是 404：轨迹确实存在，只是不给看。返回 404 会让运维
        # 排查时误以为记录丢了。
        raise HTTPException(status_code=403, detail="无权查看该轨迹")
    return {key: value for key, value in run.items() if key != "credential_id"}
