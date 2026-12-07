"""Agent 外壳最小版的工具层：两个工具 + 参数白名单 + 可审计轨迹。

设计见 `docs/adr/0004-auditable-tool-calls.md`。三条不可退让的约束：

1. **身份不从参数来**：工具签名里没有任何 groups / principal 参数，身份只存在于
   `ToolContext.principal_tags`，由调用方注入。模型即使硬塞 `groups`，也只会得到
   `invalid_args`。
2. **拒绝也要留痕**：`ToolRunner.call()` 抛异常之前一定先追加一条 `AuditEvent`。
   轨迹里只留成功路径，等于把攻击证据删掉。
3. **引用封闭**：`answer_with_citations` 只能引用上一次 `search_documents` 返回过的
   chunk id。
"""

from __future__ import annotations

import copy
import hashlib
import json
import time
from dataclasses import dataclass, field
from collections.abc import Callable, Mapping
from types import MappingProxyType
from typing import Any

from .acl import normalize_tags
from .embedding import Embedder
from .generate import Answer, DeepSeekGenerator, GenerationError, answer_extractively, answer_with_llm
from .retrieve import RetrievedChunk, retrieve

# 硬上限：两个工具，最多两次调用。第 3 次不再执行。
MAX_TOOL_CALLS = 2

# top_k 的边界由代码定，不由模型定：模型传 10000 也只会被夹住或拒绝。
MAX_TOP_K = 20

# 每个工具接受的参数键。白名单之外的键一律 invalid_args ——
# 这是「模型不能在工具参数里拓宽权限」的机制，不是注释。
# 用 frozenset + MappingProxyType：模块级可变 dict 会被任何 import 它的人改掉，
# 白名单一旦能被外部加一个 "groups"，guardrail 就不是 guardrail 了。
TOOL_SPECS: Mapping[str, Mapping[str, frozenset[str]]] = MappingProxyType(
    {
        "search_documents": MappingProxyType(
            {"required": frozenset({"query"}), "optional": frozenset({"top_k"})}
        ),
        "answer_with_citations": MappingProxyType(
            {"required": frozenset({"question", "chunk_ids"}), "optional": frozenset()}
        ),
    }
)

# 审计里明确写着过滤发生在哪一层，避免读者以为 ACL 可能在应用层做。
ACL_FILTER_LAYER = "where-before-limit"

# chunk_ids 的长度上限。可用 id 本来就不会超过 top_k，比这更长一定是错的输入。
MAX_CHUNK_IDS = MAX_TOP_K

# 审计里对 model_args 的限制：模型能控制这段长度，不能让它往日志里塞几百 KB。
MAX_AUDIT_STR = 2000
MAX_AUDIT_ITEMS = 100

# 截断标记的前缀。用 \x00 开头，JSON 参数里不可能出现这个键
# （模型给的键是正常字符串），所以审计读者能确定它是工具自己加的。
AUDIT_MARKER = "\x00truncated"


def _clip(text: str) -> str:
    """把字符串裁到审计上限，裁过就留标记。

    用户输入里的哨兵字符会被转义成可见形式，所以轨迹里出现的 `\x00truncated`
    **只可能来自本函数**，不可能是模型伪造的。
    """
    if "\x00" in text:
        text = text.replace("\x00", "\\x00")
    if len(text) <= MAX_AUDIT_STR:
        return text
    return f"{text[:MAX_AUDIT_STR]}{AUDIT_MARKER}:{len(text) - MAX_AUDIT_STR}chars"



class ToolFailure(RuntimeError):
    """工具调用失败。抛出前对应的事件已经写入轨迹。"""


class InvalidToolArgs(ToolFailure):
    """参数不合法：未知键、缺必填、类型或取值越界。属于拒绝，不是崩溃。"""


class PermissionDenied(ToolFailure):
    """guardrail 拒绝：越权参数或引用未检索到的 chunk。"""


class ToolBudgetExceeded(ToolFailure):
    """超过调用上限。"""


@dataclass(frozen=True)
class AuditEvent:
    """一次工具**尝试**的完整留痕。失败与被拒的尝试同样占一条。"""

    call_index: int
    tool: str
    model_args: dict[str, Any]
    validated_args: dict[str, Any] | None
    principal_tags: tuple[str, ...]
    decision: str  # ok | denied | invalid_args | error | capped
    reason: str
    summary: dict[str, Any] = field(default_factory=dict)
    elapsed_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        """返回可安全交给外部消费的副本。

        不拷贝的话，拿到的 dict 直接指向内部结构，改一下就篡改了历史 ——
        与「append-only」直接冲突。
        """
        return copy.deepcopy({
            "call_index": self.call_index,
            "tool": self.tool,
            "model_args": self.model_args,
            "validated_args": self.validated_args,
            "principal_tags": list(self.principal_tags),
            "decision": self.decision,
            "reason": self.reason,
            "summary": self.summary,
            "elapsed_ms": round(self.elapsed_ms, 3),
        })


def _trim_for_audit(value: Any, *, depth: int = 0) -> Any:
    """把任意值裁成能安全落盘的形状。

    模型能控制参数长度，而审计日志不该被一个 200KB 的 query 撑爆。
    字符串与列表都截断，并在截断时留下可识别的标记。
    """
    if depth > 6:
        return "<too-deep>"
    if isinstance(value, str):
        return _clip(value)
    if isinstance(value, dict):
        items = list(value.items())
        # 键也要截断：模型能在 JSON 参数里放任意长的键，
        # 只截值会让一条记录被单个键撑到上限的 25 倍。
        trimmed = {
            _clip(str(key)): _trim_for_audit(item, depth=depth + 1)
            for key, item in items[:MAX_AUDIT_ITEMS]
        }
        if len(items) > MAX_AUDIT_ITEMS:
            trimmed[f"{AUDIT_MARKER}:keys"] = len(items) - MAX_AUDIT_ITEMS
        return trimmed
    if isinstance(value, (list, tuple, set)):
        ordered = list(value)
        out = [_trim_for_audit(item, depth=depth + 1) for item in ordered[:MAX_AUDIT_ITEMS]]
        if len(ordered) > MAX_AUDIT_ITEMS:
            out.append(f"{AUDIT_MARKER}:{len(ordered) - MAX_AUDIT_ITEMS}items")
        return out
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return _clip(repr(value))


@dataclass(frozen=True)
class ToolContext:
    """一次会话的固定身份与依赖。

    `principal_tags` 必填且不接受 `None`：`None` 表示「调用方没想清楚」，
    那应该在构造时就炸掉。要表达「没有身份」，显式传空元组 —— 那是 W2 的
    fail-closed 语义，检索会返回 0 行。
    """

    conn: Any
    embedder: Embedder
    principal_tags: tuple[str, ...]
    generator: DeepSeekGenerator | None = None
    min_score: float | None = 0.0
    fallback_extractive: bool = False
    on_progress: Callable[[dict], None] | None = None

    def __post_init__(self) -> None:
        if self.principal_tags is None:
            raise ValueError(
                "principal_tags 必须显式传入。"
                "没有身份请传空元组 ()（fail-closed：什么都看不到），"
                "不要传 None。"
            )
        object.__setattr__(self, "principal_tags", normalize_tags(self.principal_tags))


class ToolRunner:
    """执行工具调用、施加 guardrail、把每次尝试写进轨迹。

    刻意同步：embedding 与生成都是阻塞调用。
    """

    specs = TOOL_SPECS

    def __init__(self, ctx: ToolContext, *, max_calls: int = MAX_TOOL_CALLS) -> None:
        if max_calls < 1:
            raise ValueError("max_calls 必须 >= 1")
        self._ctx = ctx
        self._max_calls = max_calls
        self._events: list[AuditEvent] = []
        # 上一次 search_documents 的结果，供 answer_with_citations 做引用封闭校验
        self._last_results: list[RetrievedChunk] = []

    # ---------- 身份 ----------

    @property
    def ctx(self) -> ToolContext:
        """构造时绑定的上下文（只读）。

        调用方需要拿它做同一性校验：复用 runner 时，**身份以 runner 里的
        `ToolContext` 为准**，不是调用方另外传的那个。没有这个属性，
        “我传了 ctx，所以身份是我给的”就只能靠猜。
        """
        return self._ctx

    # ---------- 轨迹 ----------

    @property
    def events(self) -> tuple[AuditEvent, ...]:
        """只读视图。轨迹 append-only，不提供修改或删除接口。

        返回**深拷贝**：`frozen=True` 只挡字段赋值，挡不住
        `events[0].model_args["query"] = ...` 这种改内部 dict 的路径。
        事件最多几条，拷贝成本可以忽略。
        """
        return tuple(copy.deepcopy(event) for event in self._events)

    def trace_json(self) -> str:
        return json.dumps([event.to_dict() for event in self._events], ensure_ascii=False)

    @property
    def calls_used(self) -> int:
        return len(self._events)

    # ---------- 调用入口 ----------

    def call(self, tool: str, args: dict[str, Any] | None = None) -> Any:
        """执行一次工具调用。**任何**失败（包括参数容器类型不对）都会先写入轨迹。"""
        index = len(self._events)
        started = time.perf_counter()
        publish = self._ctx.on_progress

        # 先给 model_args 一个能安全序列化的副本。容器本身类型不对时，
        # 这段就是轨迹里唯一能说明「模型到底传了什么」的证据。
        if args is None:
            raw_args: dict[str, Any] = {}
            container_ok = True
        elif isinstance(args, dict):
            # 深拷贝：浅拷贝会让调用方事后改掉嵌套 list/dict，篡改历史。
            try:
                raw_args = copy.deepcopy(args)
            except Exception as exc:  # noqa: BLE001 - 不可拷贝的东西不该让整次调用失败
                # repr 本身也可能炸（超深嵌套会 RecursionError），
                # 兜不住就会「拒绝但不留痕」，违反本模块第 2 条不变量。
                try:
                    detail = repr(args)[:MAX_AUDIT_STR]
                except Exception:  # noqa: BLE001
                    detail = f"<unrepresentable {type(args).__name__}>"
                raw_args = {
                    "_unserialisable": detail,
                    "_error": type(exc).__name__,
                }
            container_ok = True
        else:
            raw_args = {"_invalid_container": repr(args)[:MAX_AUDIT_STR]}
            container_ok = False

        def record(
            decision: str,
            reason: str,
            *,
            validated: dict[str, Any] | None = None,
            summary: dict[str, Any] | None = None,
        ) -> None:
            self._events.append(
                AuditEvent(
                    call_index=index,
                    tool=_clip(str(tool)),
                    model_args=_trim_for_audit(raw_args),
                    validated_args=_trim_for_audit(validated) if validated else None,
                    principal_tags=self._ctx.principal_tags,
                    decision=decision,
                    reason=_clip(reason),
                    summary=_trim_for_audit(summary or {}),
                    elapsed_ms=(time.perf_counter() - started) * 1000,
                )
            )

            if publish and decision != "ok":
                publish({"type": "step", "index": index, "state": "error", "decision": decision,
                         "tool": tool if tool in ("search_documents", "answer_with_citations") else "unknown",
                         "elapsed_ms": round(self._events[-1].elapsed_ms)})

        # 0. 容器与工具名类型（在碰任何业务逻辑之前）
        if not container_ok:
            record(
                "invalid_args",
                f"args 必须是 dict，收到 {type(args).__name__}",
            )
            raise InvalidToolArgs(f"args 必须是 dict，收到 {type(args).__name__}")

        if not isinstance(tool, str):
            record("invalid_args", f"tool 必须是字符串，收到 {type(tool).__name__}")
            raise InvalidToolArgs(f"tool 必须是字符串，收到 {type(tool).__name__}")

        # 1. 调用预算
        if index >= self._max_calls:
            record("capped", f"超过工具调用上限 {self._max_calls} 次，未执行")
            raise ToolBudgetExceeded(f"超过工具调用上限 {self._max_calls} 次")

        # 2. 工具名
        spec = self.specs.get(tool)
        if spec is None:
            record("invalid_args", f"未知工具 {tool!r}；可用: {sorted(self.specs)}")
            raise InvalidToolArgs(f"未知工具 {tool!r}")

        # 3. 参数白名单与必填（模型传什么都不信）
        allowed = spec["required"] | spec["optional"]
        # 键可能不是字符串（从 Python 调用时）；直接 sorted 混合类型会抛裸 TypeError，
        # 而且是在 record() 之前 —— 那就变成「拒绝但不留痕」。
        unknown = sorted(map(str, set(raw_args) - allowed))
        if unknown:
            record(
                "invalid_args",
                f"参数 {unknown} 不在白名单内；该工具只接受 {sorted(allowed)}",
            )
            raise InvalidToolArgs(f"不允许的参数: {unknown}")
        missing = sorted(spec["required"] - set(raw_args))
        if missing:
            record("invalid_args", f"缺少必填参数 {missing}")
            raise InvalidToolArgs(f"缺少必填参数: {missing}")

        # 4. 分派
        if publish:
            query = raw_args.get("query")
            publish({"type": "step", "index": index, "tool": tool, "state": "running",
                     "query": query[:2000] if isinstance(query, str) else ""})
        try:
            value, validated, summary = self._dispatch(tool, raw_args, record)
        except (InvalidToolArgs, PermissionDenied):
            raise
        except Exception as exc:  # noqa: BLE001 - 运行期失败也要留痕
            record("error", f"{type(exc).__name__}: {exc}")
            raise ToolFailure(f"工具 {tool} 执行失败: {exc}") from exc

        record("ok", "执行完成", validated=validated, summary=summary)
        if publish:
            update = {"type": "step", "index": index, "tool": tool, "state": "done",
                      "elapsed_ms": round(self._events[-1].elapsed_ms)}
            if tool == "search_documents":
                update["sources"] = [
                    {
                        "file": item.source_path.rsplit("/", 1)[-1],
                        "segment": item.chunk_index + 1,
                        "source_location": item.source_location,
                    }
                    for item in value
                ]
            elif tool == "answer_with_citations":
                update.update(citations=len(value.citations), refused=value.refused, generated=value.generated)
            publish(update)
        return value

    def _dispatch(self, tool: str, args: dict, record) -> tuple[Any, dict, dict]:
        if tool == "search_documents":
            return self._search(args, record)
        return self._answer(args, record)

    # ---------- 两个工具 ----------

    def _search(self, args: dict[str, Any], record) -> tuple[Any, dict, dict]:
        # 先清空引用窗口：检索一旦开始，旧窗口就作废。
        # 否则「上一次检索结果」会变成「上一次**成功**的检索」，而失败的那次不出现在语义里，
        # 审计的人得自己推。fail-closed 的做法是失败后什么都不引用。
        self._last_results = []

        query = args["query"]
        if not isinstance(query, str) or not query.strip():
            record("invalid_args", "query 必须是非空字符串")
            raise InvalidToolArgs("query 必须是非空字符串")

        top_k = args.get("top_k", 5)
        if isinstance(top_k, bool) or not isinstance(top_k, int):
            record("invalid_args", f"top_k 必须是整数，收到 {type(top_k).__name__}")
            raise InvalidToolArgs("top_k 必须是整数")
        if not 1 <= top_k <= MAX_TOP_K:
            record("invalid_args", f"top_k 必须在 1..{MAX_TOP_K}，收到 {top_k}")
            raise InvalidToolArgs(f"top_k 必须在 1..{MAX_TOP_K}")

        validated = {"query": query, "top_k": top_k}
        # 身份只来自 ctx，永远不会出现在 validated 里
        results = retrieve(
            self._ctx.conn,
            self._ctx.embedder,
            query,
            top_k=top_k,
            min_score=self._ctx.min_score,
            principal_tags=self._ctx.principal_tags,
        )

        # 第二道防线：不信任 retrieve 一定过滤对了。
        # ACL 的主要保证在 SQL 的 WHERE 里，但那是**另一层**的代码；一旦它回归、
        # 被改错、或者有人往工具层接了一个绕过 WHERE 的检索实现，这里必须拦住。
        # 没有这道断言，“ACL 在工具路径上成立”就完全依赖 retrieve 自己。
        leaked = [
            item
            for item in results
            if not (set(item.acl_tags) & set(self._ctx.principal_tags))
        ]
        if leaked:
            self._last_results = []
            record(
                "denied",
                f"检索返回了 {len(leaked)} 条无权访问的片段（principal="
                f"{list(self._ctx.principal_tags)}，命中标签="
                f"{sorted({t for i in leaked for t in i.acl_tags})}）。"
                "这是检索层回归，不是模型的问题 —— 已丢弃整批结果。",
                validated=validated,
                summary={
                    "acl_filter": ACL_FILTER_LAYER,
                    "acl_postcheck": "leak",
                    "leaked_chunk_ids": [item.chunk_id for item in leaked],
                    "result_count": 0,
                },
            )
            raise PermissionDenied(
                "检索层返回了无权访问的片段，已丢弃整批结果（见轨迹）"
            )

        self._last_results = list(results)

        summary = {
            "result_count": len(results),
            "chunk_ids": [item.chunk_id for item in results],
            "scores": [round(item.score, 4) for item in results],
            "acl_tags_seen": sorted({tag for item in results for tag in item.acl_tags}),
            "acl_filter": ACL_FILTER_LAYER,
            # 第二道防线真的跑过了，不是声明。审计时能区分「没检查」和「检查通过」。
            "acl_postcheck": "passed",
            # 这一批结果的来源调用序号（record 还没写入，所以就是当前长度）
            "search_call_index": len(self._events),
        }
        return results, validated, summary

    def _answer(self, args: dict[str, Any], record) -> tuple[Answer, dict, dict]:
        question = args["question"]
        if not isinstance(question, str) or not question.strip():
            record("invalid_args", "question 必须是非空字符串")
            raise InvalidToolArgs("question 必须是非空字符串")

        chunk_ids = args["chunk_ids"]
        if not isinstance(chunk_ids, (list, tuple)):
            record("invalid_args", "chunk_ids 必须是列表")
            raise InvalidToolArgs("chunk_ids 必须是列表")
        # 长度上限：可用 id 本来就不会超过 top_k（≤20）。没有上限时，
        # 模型可以传 20k 条把去重/校验变成秒级卡顿，并把日志撑大。
        if len(chunk_ids) > MAX_CHUNK_IDS:
            record(
                "invalid_args",
                f"chunk_ids 有 {len(chunk_ids)} 条，超过上限 {MAX_CHUNK_IDS}",
            )
            raise InvalidToolArgs(f"chunk_ids 超过上限 {MAX_CHUNK_IDS}")
        if any(isinstance(i, bool) or not isinstance(i, int) for i in chunk_ids):
            record("invalid_args", "chunk_ids 只能包含整数")
            raise InvalidToolArgs("chunk_ids 只能包含整数")

        # 去重但保留首次出现顺序：重复 id 会变成重复引用，白占上下文
        deduped = list(dict.fromkeys(chunk_ids))

        available = {item.chunk_id: item for item in self._last_results}
        outside = [i for i in deduped if i not in available]
        if outside:
            # 模型编了一个不在本次检索结果里的 id —— 这是引用越界，直接拒绝
            record(
                "denied",
                f"chunk id {outside} 不在上一次检索结果内；可用于引用的只有 "
                f"{sorted(available)}",
                validated={"question": question, "chunk_ids": deduped},
                summary={"requested": deduped, "available": sorted(available)},
            )
            raise PermissionDenied(f"引用了未检索到的 chunk: {outside}")

        # 空列表是合法的：表示「没有可引用的片段」，产出的是如实拒答。
        # 这与 W2 的 fail-closed 一致 —— 看不见不是报错，是看不见。
        picked = [available[i] for i in deduped]
        validated = {"question": question, "chunk_ids": deduped}
        fallback_reason = None
        if self._ctx.generator is None or not picked:
            answer = answer_extractively(picked)
        else:
            try:
                answer = answer_with_llm(question, picked, self._ctx.generator)
            except GenerationError:
                if not self._ctx.fallback_extractive:
                    raise
                answer = answer_extractively(picked)
                fallback_reason = "generation_error"

        summary = {
            "chunk_ids": deduped,
            "duplicates_dropped": len(chunk_ids) - len(deduped),
            # 引用编号 [n] 与真实 chunk id 的对应关系：审计时靠它还原模型引用了什么
            "citation_map": {str(c.index): c.chunk.chunk_id for c in answer.citations},
            "answer_chars": len(answer.text),
            "answer_sha256": hashlib.sha256(answer.text.encode("utf-8")).hexdigest(),
            "invalid_refs": list(answer.invalid_refs),
            "refused": answer.refused,
            "unsupported": answer.unsupported,
            "generated": answer.generated,
            "model": answer.model,
            "acl_filter": ACL_FILTER_LAYER,
        }
        if fallback_reason:
            summary["fallback_reason"] = fallback_reason
        return answer, validated, summary
