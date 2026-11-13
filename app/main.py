"""HTTP 服务入口。

    GET  /health              存活与库连通性
    POST /v1/ask              问答（需要 Bearer 凭据）
    GET  /v1/traces/{id}      取回一次问答的完整轨迹
    POST /v1/tasks            创建异步差旅报销任务
    GET  /v1/tasks/{id}       轮询状态及证据
    POST /v1/tasks/{id}/input 补充行程信息
    POST /v1/tasks/{id}/confirm 确认草稿并安排模拟提交

## 为什么是 `def` 而不是 `async def`

检索与生成都是阻塞调用（psycopg 同步连接、模型推理、HTTP 请求 DeepSeek）。
写成 `async def` 再在里面对阻塞调用，会堵住事件循环，并发直接退化成串行。
写成 `def`，FastAPI 会把它丢进 threadpool，并发可用但每个线程各占一个数据库连接。

演示级就这样。生产该换成异步驱动 + 连接池，或者干脆用同步 WSGI。

## 单进程内的连接模型

每个请求 `connect()` 一次、用完关掉。没有连接池 —— psycopg 的 `Connection`
不是线程安全的，跨线程共享会出难以复现的错误；演示流量也用不到。

成本：一次 TCP + 认证握手，约 1–3 ms，相对 2.6 s 的模型往返可以忽略。
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Path, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .audit_store import fetch_run
from .config import Settings
from .db import connect, ensure_schema
from .embedding import build_embedder
from .generate import DeepSeekGenerator, GenerationError
from .identity import IdentityError, Principal, load_table, resolve
from .orchestrator import OrchestrationError
from .service import AskRequest, Deps, answer, to_payload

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
            # 语义与 `app.ask --extractive` 一致。但要在日志里说清楚。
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


def _task_connection():
    conn = connect(_STATE["settings"].database_url)
    try:
        yield conn
    finally:
        conn.close()


app.include_router(task_router(_principal, _task_connection))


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


@app.post("/v1/ask")
def answer_route(
    request: AskRequest,
    response: Response,
    principal: Principal = Depends(_principal),
) -> dict:
    """问答。慢 —— 一次 2–5 秒，调用方不要把超时设成 3 秒。

    响应头 `X-Request-Id` 与轨迹里的 `request_id` 一致，拿它去查
    `GET /v1/traces/{id}`。
    """
    deps = _deps()
    try:
        result = answer(deps, principal, request)
    except OrchestrationError as exc:
        # 编排失败说明检索或生成坏了，是上游故障而不是调用方错 → 502。
        log.error("编排失败: %s", exc)
        raise HTTPException(status_code=502, detail="问答流程失败，详见服务日志") from exc
    finally:
        try:
            deps.conn.rollback()
            deps.conn.close()
        except Exception:  # noqa: BLE001
            log.exception("关闭连接失败")

    response.headers["X-Request-Id"] = result.request_id
    return to_payload(result)


@app.get("/v1/traces/{request_id}")
def trace_route(
    request_id: str = Path(min_length=8, max_length=64),
    principal: Principal = Depends(_principal),
) -> dict:
    """取回轨迹。

    只允许发起凭据读取轨迹，以完整凭据指纹判定归属，不按组标签放行。
    旧记录没有可信的凭据归属，拒绝通过 HTTP 读取，不回退到名称或组匹配。
    """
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
