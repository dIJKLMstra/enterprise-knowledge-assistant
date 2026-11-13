"""带引用的生成。

两个关键约束，都是为了避免「看起来很像答案」的幻觉：

1. prompt 只允许使用给定片段，并且每个事实后面必须标 [n]；
2. 代码侧校验 [n] 是否真的存在于本次检索结果里 —— 模型编出来的编号会被
   单独记录并从引用列表中剔除，不会原样透给用户。

生成走 DeepSeek（OpenAI 兼容 /chat/completions）。没有 key 时可以退到
抽取式回答：直接引用命中片段，明确标注「未生成」，绝不假装是模型总结。
"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field

from .embedding import Embedder
from .retrieve import RetrievedChunk, retrieve

RETRY_STATUS = {408, 409, 425, 429, 500, 502, 503, 504}
CITATION_PATTERN = re.compile(r"\[(\d{1,2})\]")
MAX_CONTEXT_CHARS_PER_CHUNK = 1200
# 拒答的固定前缀：让「材料不足」是一个可判定的信号，而不是靠猜语气。
REFUSAL_PREFIX = "现有资料未覆盖"

SYSTEM_PROMPT = (
    "你是企业内部知识助手。只能依据给定的参考片段回答，不得使用片段之外的知识。\n"
    "规则：\n"
    "1. 每个结论句后面必须标注来源编号，格式为 [1]、[2]，可多个并列如 [1][3]。\n"
    "2. 只允许引用给定片段的编号，不要发明编号。\n"
    "3. 如果片段不足以回答，必须以「现有资料未覆盖」开头，简要说明缺什么，不要猜测。\n"
    "4. 用中文回答，简洁、可执行，不要复述规则本身。"
)


class GenerationError(RuntimeError):
    pass


class _RetryableGenerationError(GenerationError):
    """限流 / 超时 / 5xx：值得退避重试。"""


@dataclass
class Citation:
    index: int
    chunk: RetrievedChunk


@dataclass
class Answer:
    text: str
    citations: list[Citation] = field(default_factory=list)
    invalid_refs: list[int] = field(default_factory=list)
    cited_indexes: list[int] = field(default_factory=list)
    # 有结论但支不住（危险）：与下面「如实拒答」是两件事。
    unsupported: bool = False
    # 材料不足、如实拒答（正确行为，不应被当成失败）。
    refused: bool = False
    model: str = ""
    generated: bool = True
    prompt_tokens: int = 0
    completion_tokens: int = 0


def build_context(results: list[RetrievedChunk]) -> str:
    blocks = []
    for rank, item in enumerate(results, start=1):
        body = item.content.strip()[:MAX_CONTEXT_CHARS_PER_CHUNK]
        blocks.append(f"[{rank}] 来源: {item.source_path}（第 {item.chunk_index} 块）\n{body}")
    return "\n\n".join(blocks)


def build_messages(question: str, results: list[RetrievedChunk]) -> list[dict[str, str]]:
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {
            "role": "user",
            "content": (
                f"参考片段：\n\n{build_context(results)}\n\n"
                f"问题：{question}\n\n"
                "请依据上述片段作答，并标注来源编号。"
            ),
        },
    ]


def parse_citations(
    text: str, results: list[RetrievedChunk]
) -> tuple[list[Citation], list[int], list[int]]:
    """把 [n] 分类成「真实引用」和「模型编造的编号」。"""
    indexes: list[int] = []
    for match in CITATION_PATTERN.finditer(text):
        value = int(match.group(1))
        if value not in indexes:
            indexes.append(value)

    valid = {rank for rank in indexes if 1 <= rank <= len(results)}
    invalid = [rank for rank in indexes if rank not in valid]
    citations = [Citation(index=rank, chunk=results[rank - 1]) for rank in sorted(valid)]
    return citations, invalid, sorted(valid)


class DeepSeekGenerator:
    """DeepSeek chat completions，OpenAI 兼容协议。"""

    def __init__(
        self,
        api_key: str,
        model: str = "deepseek-chat",
        base_url: str = "https://api.deepseek.com",
        timeout: float = 120.0,
        max_retries: int = 3,
        retry_backoff: float = 1.5,
        temperature: float = 0.0,
    ) -> None:
        if not api_key:
            raise GenerationError("缺少 DEEPSEEK_API_KEY，无法调用生成模型")
        self.api_key = api_key
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.max_retries = max(0, max_retries)
        self.retry_backoff = max(0.0, retry_backoff)
        self.temperature = temperature

    def _post(
        self, messages: list[dict[str, str]], *, max_tokens: int | None = None
    ) -> dict:
        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": self.temperature,
            "stream": False,
        }
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        request = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
            if exc.code in RETRY_STATUS:
                raise _RetryableGenerationError(
                    f"生成接口返回 {exc.code}: {detail}"
                ) from exc
            raise GenerationError(f"生成接口返回 {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise _RetryableGenerationError(f"无法连接生成接口: {exc.reason}") from exc
        except TimeoutError as exc:
            raise _RetryableGenerationError(f"生成接口超时（{self.timeout}s）") from exc

        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise GenerationError(f"生成接口返回非 JSON: {raw[:200]!r}") from exc

    def complete(
        self, messages: list[dict[str, str]], *, max_tokens: int | None = None
    ) -> Answer:
        body: dict = {}
        last: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                body = (
                    self._post(messages) if max_tokens is None
                    else self._post(messages, max_tokens=max_tokens)
                )
                break
            except _RetryableGenerationError as exc:
                last = exc
                if attempt == self.max_retries:
                    raise GenerationError(f"重试 {self.max_retries} 次后仍失败: {last}") from exc
                if self.retry_backoff:
                    time.sleep(self.retry_backoff * (2**attempt))

        choices = body.get("choices")
        if not isinstance(choices, list) or not choices:
            raise GenerationError(f"响应缺少 choices: {str(body)[:300]}")
        message = choices[0].get("message") or {}
        text = (message.get("content") or "").strip()
        if not text:
            raise GenerationError("模型返回了空回答")

        usage = body.get("usage") or {}
        return Answer(
            text=text,
            model=body.get("model") or self.model,
            prompt_tokens=int(usage.get("prompt_tokens") or 0),
            completion_tokens=int(usage.get("completion_tokens") or 0),
        )


def is_refusal(text: str) -> bool:
    """模型是否按约定如实拒答。

    拒答与「编了却没引用」必须分开：前者是护栏生效，后者是幻觉，
    两者的处置（退出码、告警文案）完全不同。
    """
    head = text.strip()[:60]
    return head.startswith(REFUSAL_PREFIX) or REFUSAL_PREFIX in head


def answer_with_llm(
    question: str,
    results: list[RetrievedChunk],
    generator: DeepSeekGenerator,
) -> Answer:
    answer = generator.complete(build_messages(question, results))
    citations, invalid, cited = parse_citations(answer.text, results)
    answer.citations = citations
    answer.invalid_refs = invalid
    answer.cited_indexes = cited
    # 拒答口径以文本为准，不看有没有引用。
    # 原来的 `not citations and is_refusal(...)` 会把「拒答 + 诚实标注相关片段」误判成
    # 作答：模型说「现有资料未覆盖年假规则，只找到离职补偿那条[1]」，明明拒答了主题，
    # 却因为 citations 非空而 refused=False，被上游记成「该拒答却作答」。P6 基线实测踩到。
    answer.refused = is_refusal(answer.text)
    # 给了结论却一个合法引用都没有，且不是拒答 → 无依据，调用方必须显式呈现
    answer.unsupported = not citations and not answer.refused
    return answer


def answer_extractively(results: list[RetrievedChunk], *, limit: int = 3) -> Answer:
    """没有生成模型时的兜底：只摘原文，绝不编造。"""
    if not results:
        return Answer(
            text="现有资料未覆盖该问题。",
            model="extractive",
            generated=False,
            refused=True,
        )

    picked = results[:limit]
    lines = [
        "（未调用生成模型，以下为检索到的原文摘录，未做总结）",
        "",
    ]
    citations = []
    for rank, item in enumerate(picked, start=1):
        snippet = " ".join(item.content.split())[:300]
        lines.append(f"[{rank}] {item.source_path}（第 {item.chunk_index} 块）：{snippet}")
        citations.append(Citation(index=rank, chunk=item))
    return Answer(
        text="\n".join(lines),
        citations=citations,
        cited_indexes=[item.index for item in citations],
        model="extractive",
        generated=False,
    )


def format_citations(answer: Answer) -> str:
    if not answer.citations:
        return "  引用: （无）"
    lines = ["  引用:"]
    for citation in answer.citations:
        chunk = citation.chunk
        lines.append(
            f"    [{citation.index}] {chunk.source_path} "
            f"（第 {chunk.chunk_index} 块，score={chunk.score:.4f}）"
        )
    return "\n".join(lines)


def retrieve_and_answer(
    question: str,
    *,
    conn,
    embedder: Embedder,
    generator: DeepSeekGenerator | None,
    top_k: int = 5,
    min_score: float | None = 0.0,
    principal_tags: tuple[str, ...] | list[str] | None,
) -> tuple[list[RetrievedChunk], Answer]:
    """给 API 层复用的组合入口。

    刻意保持同步：embedding 与生成都是阻塞调用。FastAPI 里用普通 `def` 端点
    会自动扔到线程池；写成 async 反而会把事件循环卡住。

    `principal_tags` 没有默认值：让「忘了传身份」在第一次运行就炸成一个 TypeError，
    而不是默默拿到最小权限、以为自己在做鉴权而实际上什么都没验。
    显式传 None 仍然允许（语义：调用方明确表示没有身份 → 只有 public）；
    要表达「什么都看不到」请传空元组。
    """
    results = retrieve(
        conn,
        embedder,
        question,
        top_k=top_k,
        min_score=min_score,
        principal_tags=principal_tags,
    )
    if generator is None or not results:
        return results, answer_extractively(results)
    return results, answer_with_llm(question, results, generator)
