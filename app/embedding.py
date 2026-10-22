"""Embedding provider 抽象。

三种实现：
- fake  : 本地确定性 hash embedding，**仅用于无网络时验证链路**，没有真实语义质量
- openai: 调用 OpenAI 兼容的 /v1/embeddings 接口，需要 OPENAI_API_KEY
- local : 本地 sentence-transformers 模型（可选依赖，需自行安装）

注意：DeepSeek 没有公开的 embedding API，不能复用你现有的 DeepSeek key。
"""

from __future__ import annotations

import hashlib
import json
import math
import time
import urllib.error
import urllib.request
from typing import Protocol

FAKE_DIM = 1536
RETRY_STATUS = {408, 409, 425, 429, 500, 502, 503, 504}


class EmbeddingError(RuntimeError):
    pass


class _RetryableError(EmbeddingError):
    """可重试的临时故障（限流、超时、5xx）。"""


class Embedder(Protocol):
    name: str
    dim: int

    def embed(self, texts: list[str]) -> list[list[float]]: ...


class FakeEmbedder:
    """字符 bigram hashing trick。相似文本会得到相似向量，但不具备真实语义能力。

    它的唯一用途是：在还没有 API key / 网络时，把「导入 → 切分 → 入库」跑通。
    任何检索质量结论都不能基于它得出。
    """

    def __init__(self, dim: int = FAKE_DIM) -> None:
        if dim <= 0:
            raise ValueError("dim 必须为正整数")
        self.dim = dim
        self.name = f"fake-hashing-{dim}"

    def _one(self, text: str) -> list[float]:
        vec = [0.0] * self.dim
        normalized = " ".join(text.lower().split())
        if not normalized:
            return vec

        for i in range(len(normalized) - 1):
            gram = normalized[i : i + 2]
            digest = hashlib.blake2b(gram.encode("utf-8"), digest_size=8).digest()
            value = int.from_bytes(digest, "big")
            index = value % self.dim
            sign = 1.0 if (value >> 63) & 1 else -1.0
            vec[index] += sign

        norm = math.sqrt(sum(v * v for v in vec))
        if norm == 0:
            return vec
        return [v / norm for v in vec]

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [self._one(t) for t in texts]


class OpenAIEmbedder:
    """OpenAI 兼容 embedding 接口（也可指向自建网关，改 OPENAI_BASE_URL）。"""

    def __init__(
        self,
        api_key: str,
        model: str = "text-embedding-3-small",
        dim: int = 1536,
        base_url: str = "https://api.openai.com/v1",
        batch_size: int = 64,
        timeout: float = 60.0,
        max_retries: int = 3,
        retry_backoff: float = 1.0,
    ) -> None:
        if not api_key:
            raise EmbeddingError(
                "缺少 OPENAI_API_KEY。要么在 .env 里填 key，"
                "要么用 --provider fake 仅验证链路。"
            )
        self.api_key = api_key
        self.model = model
        self.dim = dim
        self.base_url = base_url.rstrip("/")
        self.batch_size = max(1, batch_size)
        self.timeout = timeout
        self.max_retries = max(0, max_retries)
        self.retry_backoff = max(0.0, retry_backoff)
        self.name = f"openai:{model}"

    def _post(self, batch: list[str]) -> list[list[float]]:
        payload: dict[str, object] = {"model": self.model, "input": batch}
        # dimensions 参数只有 text-embedding-3-* 支持
        if self.model.startswith("text-embedding-3"):
            payload["dimensions"] = self.dim

        request = urllib.request.Request(
            f"{self.base_url}/embeddings",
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
                raise _RetryableError(f"embedding 接口返回 {exc.code}: {detail}") from exc
            raise EmbeddingError(f"embedding 接口返回 {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise _RetryableError(f"无法连接 embedding 接口: {exc.reason}") from exc
        except TimeoutError as exc:
            raise _RetryableError(f"embedding 接口超时（{self.timeout}s）") from exc

        try:
            body = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise EmbeddingError(f"embedding 接口返回非 JSON: {raw[:200]!r}") from exc

        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data, list):
            # 网关常见形态：HTTP 200 但 body 是 {"error": ...}
            raise EmbeddingError(
                f"embedding 接口响应缺少 data 字段: {raw[:300]!r}"
            )

        # 按 index 排序，保证结果与输入顺序一致
        try:
            ordered = sorted(data, key=lambda item: item["index"])
            vectors = [item["embedding"] for item in ordered]
        except (KeyError, TypeError) as exc:
            raise EmbeddingError(f"embedding 响应结构异常: {raw[:300]!r}") from exc

        if len(vectors) != len(batch):
            raise EmbeddingError(
                f"返回向量数 {len(vectors)} 与输入条数 {len(batch)} 不一致"
            )
        for vector in vectors:
            if len(vector) != self.dim:
                raise EmbeddingError(
                    f"向量维度 {len(vector)} 与期望 {self.dim} 不一致，"
                    "请同步调整 EMBEDDING_DIM 与数据库表维度"
                )
        return vectors

    def embed(self, texts: list[str]) -> list[list[float]]:
        result: list[list[float]] = []
        for start in range(0, len(texts), self.batch_size):
            batch = texts[start : start + self.batch_size]
            result.extend(self._post_with_retry(batch))
        return result

    def _post_with_retry(self, batch: list[str]) -> list[list[float]]:
        last: _RetryableError | None = None
        for attempt in range(self.max_retries + 1):
            try:
                return self._post(batch)
            except _RetryableError as exc:
                last = exc
                if attempt == self.max_retries:
                    break
                if self.retry_backoff:
                    time.sleep(self.retry_backoff * (2**attempt))
        raise EmbeddingError(f"重试 {self.max_retries} 次后仍失败: {last}")


class LocalEmbedder:
    """sentence-transformers 本地模型（可选依赖）。"""

    def __init__(self, model: str = "BAAI/bge-small-zh-v1.5", dim: int | None = None) -> None:
        try:
            from sentence_transformers import SentenceTransformer  # type: ignore
        except ImportError as exc:  # pragma: no cover - 依赖缺失路径
            raise EmbeddingError(
                "未安装 sentence-transformers。执行 "
                "`.venv/bin/pip install sentence-transformers` 后重试。"
            ) from exc

        self._model = SentenceTransformer(model)
        detected = self._model.get_sentence_embedding_dimension()
        self.dim = int(dim or detected)
        if self.dim != detected:
            raise EmbeddingError(
                f"模型实际维度 {detected} 与 EMBEDDING_DIM={self.dim} 不一致"
            )
        self.name = f"local:{model}"

    def embed(self, texts: list[str]) -> list[list[float]]:
        vectors = self._model.encode(texts, normalize_embeddings=True)
        return [list(map(float, v)) for v in vectors]


def build_embedder(
    provider: str,
    *,
    model: str | None = None,
    dim: int = FAKE_DIM,
    api_key: str | None = None,
    base_url: str = "https://api.openai.com/v1",
) -> Embedder:
    provider = provider.strip().lower()
    if provider == "fake":
        return FakeEmbedder(dim=dim)
    if provider == "openai":
        return OpenAIEmbedder(
            api_key=api_key or "",
            model=model or "text-embedding-3-small",
            dim=dim,
            base_url=base_url,
        )
    if provider == "local":
        return LocalEmbedder(model=model or "BAAI/bge-small-zh-v1.5", dim=dim or None)
    raise ValueError(f"未知的 embedding provider: {provider!r}（可选 fake / openai / local）")
