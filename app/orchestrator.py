"""固定序列编排：`search_documents` → `answer_with_citations`。

设计见 `docs/adr/0005-fixed-sequence-orchestration.md`。这一层刻意只有一件事：

1. 调 `search_documents(query=question, top_k=...)`；
2. 把返回的 chunk id 原样交给 `answer_with_citations`。

**没有 planner、没有循环、没有重试、没有模型选工具。** 序列是模块级常量
`FIXED_SEQUENCE`，参数由第一步的输出决定。能力边界写在代码里，而不是写在注释里 ——
想加第三步，必须改这个常量并同时更新测试。

两步共享同一个 `ToolRunner`，因此共享同一条 append-only 轨迹：第一步和第二步的
`AuditEvent` 都在同一个 `call_index` 序列里，审计时能直接读出「这次回答依据的是
哪次检索」。编排层不写轨迹，也不修改轨迹 —— 它只负责调用顺序。

失败语义：任何一步抛 `ToolFailure`，编排都抛出 `OrchestrationError`，**异常对象里
带着已产生的轨迹**。失败时轨迹不可查的话，最需要审计的那次调用恰好没有记录。
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from .generate import Answer
from .retrieve import RetrievedChunk
from .tools import AuditEvent, ToolContext, ToolFailure, ToolRunner

# 固定序列本身。测试断言工具顺序时必须引用这个常量，避免「代码改了、测试还绿」。
FIXED_SEQUENCE: tuple[str, ...] = ("search_documents", "answer_with_citations")

DEFAULT_TOP_K = 5


@dataclass(frozen=True)
class ModelUsage:
    """Confirmed usage, plus reservations for calls whose usage is unknown."""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    budget_tokens: int = 0

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    @property
    def complete(self) -> bool:
        return self.budget_tokens == self.total_tokens


class OrchestrationError(RuntimeError):
    """执行失败，保留已有轨迹、用量和可公开的停止原因。"""

    def __init__(self, message: str, *, events: tuple[AuditEvent, ...],
                 stop_reason: str = "execution_error", usage: ModelUsage | None = None) -> None:
        super().__init__(message)
        self.events = tuple(events)
        self.stop_reason = stop_reason
        self.usage = usage or ModelUsage()
        self.request_id: str | None = None

    def trace_json(self) -> str:
        return json.dumps(
            [event.to_dict() for event in self.events], ensure_ascii=False
        )


@dataclass(frozen=True)
class OrchestrationResult:
    """一次执行的结果。轨迹是深拷贝快照，不随 runner 后续变化。"""

    question: str
    chunks: tuple[RetrievedChunk, ...]
    answer: Answer
    events: tuple[AuditEvent, ...]
    usage: ModelUsage | None = None

    def trace_json(self) -> str:
        return json.dumps(
            [event.to_dict() for event in self.events], ensure_ascii=False
        )


def run_fixed_sequence(
    ctx: ToolContext,
    question: str,
    *,
    top_k: int = DEFAULT_TOP_K,
    runner: ToolRunner | None = None,
) -> OrchestrationResult:
    """按固定顺序跑完两步，返回答案与共享轨迹。

    `runner` 非空时**直接使用它**，身份与依赖以 runner 内部的 `ToolContext` 为准。
    此时传入的 `ctx` 必须**就是** runner 的那一个，否则 `ValueError`：
    静默忽略 `ctx` 会让调用方以为「我传了身份，所以身份是我给的」——
    实测传 `(public,)` 的 ctx + `(public,hr)` 的 runner，回答会按 `(public,hr)` 生成，
    而调用方毫不知情。既然拦得住，就不该只写在文档里。

    `question` / `top_k` 的合法性**不在这一层校验**：直接交给工具层的白名单与
    取值检查，这样非法输入同样会留下 `invalid_args` 事件。编排层自己预校验的话，
    被拒的调用就绕过了轨迹 —— 恰好违反工具层「拒绝也要留痕」的约束。
    """
    if runner is not None and runner.ctx is not ctx:
        raise ValueError(
            "传入 runner 时 ctx 必须是 runner 绑定的那一个："
            "身份以 runner 的 ToolContext 为准，另传一个会被静默忽略。"
            "要么传同一个 ctx，要么不传 runner 让编排自己建。"
        )
    tools = runner if runner is not None else ToolRunner(ctx)

    try:
        chunks = tools.call(
            FIXED_SEQUENCE[0], {"query": question, "top_k": top_k}
        )
    except ToolFailure as exc:
        raise OrchestrationError(
            f"{FIXED_SEQUENCE[0]} 失败: {exc}", events=tools.events
        ) from exc

    # 固定序列的第二步参数完全来自第一步的输出，模型/调用方都不能插话。
    # 空列表是合法输入：工具层会产出如实拒答，而不是跳过第二步 ——
    # 「两步都执行了」本身就是可审计的事实。
    chunk_ids = [item.chunk_id for item in chunks]

    try:
        answer = tools.call(
            FIXED_SEQUENCE[1],
            {"question": question, "chunk_ids": chunk_ids},
        )
    except ToolFailure as exc:
        raise OrchestrationError(
            f"{FIXED_SEQUENCE[1]} 失败: {exc}", events=tools.events
        ) from exc

    return OrchestrationResult(
        question=question,
        chunks=tuple(chunks),
        answer=answer,
        events=tools.events,
    )
