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
from pathlib import Path
from typing import Protocol

FAKE_DIM = 1536

# 主选型：本地 bge-m3。1024 维、中英文/多语语料强、完全离线，
# 文档内容不出机器（企业数据的卖点要靠它兑现）。
DEFAULT_LOCAL_MODEL = "BAAI/bge-m3"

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
        # model 是向量参数签名的一部分：这里只放模型身份，不放维度
        # （维度由 IngestParams.dim 单独记录，避免同一模型因维度不同被判为新模型）。
        self.model = "fake-hashing"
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


def _l2_normalize(vector: list[float]) -> list[float]:
    """cosine 检索要求单位向量。

    sentence-transformers 的 normalize_embeddings=True 已经做过一次，这里再算
    一遍是幂等的：防的是不同 ST 版本的归一化行为差异，以及「库里的向量与
    查询向量尺度不一致」这种很难查的分数异常。
    零向量（全空文本）原样返回，不做除零。
    """
    norm = math.sqrt(sum(value * value for value in vector))
    if norm == 0:
        return vector
    return [value / norm for value in vector]


def _resolve_model_ref(model: str) -> str:
    """本地优先：HF 缓存里已经有这个 repo 时，直接给本地路径。

    否则 `SentenceTransformer("BAAI/bge-m3")` 每次都会向 huggingface.co
    探测更新，在国内网络下会静静卡上几分钟才超时。
    缓存里没有时才退回 repo id，让 ST 自己去下载。
    """
    if Path(model).is_dir():
        return model
    try:
        from huggingface_hub import snapshot_download  # type: ignore

        return snapshot_download(model, local_files_only=True)
    except Exception:  # noqa: BLE001 - 缓存未命中属正常情况
        return model


class LocalEmbedder:
    """sentence-transformers 本地模型，默认 BAAI/bge-m3。

    模型维度是唯一事实来源：传进来的 dim 只用于校验，不允许静默截断或补零。
    """

    def __init__(
        self,
        model: str = DEFAULT_LOCAL_MODEL,
        dim: int | None = None,
        *,
        batch_size: int = 32,
        max_seq_length: int | None = None,
        device: str | None = None,
    ) -> None:
        try:
            from sentence_transformers import SentenceTransformer  # type: ignore
        except ImportError as exc:  # pragma: no cover - 取决于本机依赖
            raise EmbeddingError(
                "未安装 sentence-transformers。执行 "
                "`.venv/bin/pip install -r requirements-local.txt` 后重试。"
            ) from exc

        try:
            self._model = SentenceTransformer(_resolve_model_ref(model), device=device)
        except Exception as exc:  # noqa: BLE001 - 加载失败原因很多，统一给可执行建议
            raise EmbeddingError(
                f"加载本地模型 {model!r} 失败: {exc}\n"
                "首次使用需要联网下载权重。国内可先设 HF_ENDPOINT=https://hf-mirror.com，"
                "或把 EMBEDDING_MODEL 指向已下载的本地目录（配合 HF_HUB_OFFLINE=1）。"
            ) from exc

        detected = self._model.get_sentence_embedding_dimension()
        if not detected:
            raise EmbeddingError(f"无法从模型 {model!r} 读取向量维度")
        self.dim = int(detected)
        if dim is not None and int(dim) != self.dim:
            raise EmbeddingError(
                f"模型 {model} 的向量维度是 {self.dim}，但当前 EMBEDDING_DIM={dim}。"
                "local provider 的维度由模型决定：删掉 EMBEDDING_DIM 或改成一致的值。"
            )

        if max_seq_length and max_seq_length > 0:
            self._model.max_seq_length = int(max_seq_length)
        self.max_seq_length = int(getattr(self._model, "max_seq_length", 0) or 0)
        self.batch_size = max(1, batch_size)
        self.model = model
        self.name = f"local:{model}"

    def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        vectors = self._model.encode(
            texts,
            batch_size=self.batch_size,
            normalize_embeddings=True,
            convert_to_numpy=True,
            show_progress_bar=False,
        )
        return [_l2_normalize([float(value) for value in vector]) for vector in vectors]


def build_embedder(
    provider: str,
    *,
    model: str | None = None,
    dim: int | None = None,
    api_key: str | None = None,
    base_url: str = "https://api.openai.com/v1",
    batch_size: int = 32,
    max_seq_length: int | None = None,
    device: str | None = None,
) -> Embedder:
    provider = provider.strip().lower()
    # 维度校验放在入口统一做：fake / openai / local 三个 provider
    # 对 dim 的处理各不相同（本地模型还会自己报一次），
    # 但「0 或负数不是合法维度」这一条对谁都成立。
    if dim is not None and dim <= 0:
        raise ValueError(f"dim 必须为正整数，当前 {dim}")
    # 注意：下面用 `is None` 而不是 `or`。dim=0 是非法输入，
    # 而 `0 or FAKE_DIM` 会把它静默洗成 1536，反而绕过了校验。
    if provider == "fake":
        return FakeEmbedder(dim=FAKE_DIM if dim is None else dim)
    if provider == "openai":
        return OpenAIEmbedder(
            api_key=api_key or "",
            model=model or "text-embedding-3-small",
            dim=1536 if dim is None else dim,
            base_url=base_url,
        )
    if provider == "local":
        return LocalEmbedder(
            model=model or DEFAULT_LOCAL_MODEL,
            dim=dim,
            batch_size=batch_size,
            max_seq_length=max_seq_length,
            device=device,
        )
    raise ValueError(f"未知的 embedding provider: {provider!r}（可选 local / fake / openai）")
