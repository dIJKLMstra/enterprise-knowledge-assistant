"""运行配置。

优先读环境变量，其次读项目根目录的 .env（由 python-dotenv 加载）。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")

DEFAULT_DATABASE_URL = "postgresql://eka:eka@127.0.0.1:5432/eka"

# 默认走本地 bge-m3：企业文档不出机器。
DEFAULT_PROVIDER = "local"
DEFAULT_LOCAL_MODEL = "BAAI/bge-m3"
# bge-m3 的已知维度，**仅用于测试断言与文档**；
# 程序里的维度永远以模型读出来的值为准（见 DEFAULT_LOCAL_DIM 的使用方）。
DEFAULT_LOCAL_DIM = 1024
DEFAULT_DEEPSEEK_MODEL = "deepseek-chat"
DEFAULT_DEEPSEEK_BASE_URL = "https://api.deepseek.com"


def default_model_for(provider: str) -> str:
    """模型默认值跟 provider 联动。

    否则 `--provider fake` 会带着配置里的 bge-m3 模型名，
    让签名凭空变化、触发不必要的整体重嵌。
    """
    normalized = provider.strip().lower()
    if normalized == "local":
        return DEFAULT_LOCAL_MODEL
    if normalized == "fake":
        return "fake-hashing"
    return "text-embedding-3-small"


@dataclass(frozen=True)
class Settings:
    database_url: str
    embedding_provider: str
    embedding_model: str
    # None 表示「由模型决定」：local provider 下不从环境变量猜维度。
    embedding_dim: int | None
    embedding_batch_size: int
    embedding_max_seq_length: int
    embedding_device: str | None
    openai_api_key: str | None
    openai_base_url: str
    deepseek_api_key: str | None
    deepseek_base_url: str
    deepseek_model: str
    chunk_size: int
    chunk_overlap: int
    top_k: int

    @classmethod
    def from_env(cls) -> "Settings":
        provider = os.getenv("EMBEDDING_PROVIDER", DEFAULT_PROVIDER).strip().lower()
        model = (os.getenv("EMBEDDING_MODEL") or default_model_for(provider)).strip()

        raw_dim = os.getenv("EMBEDDING_DIM", "").strip()
        dim: int | None = None
        if raw_dim:
            try:
                dim = int(raw_dim)
            except ValueError as exc:
                raise ValueError(f"EMBEDDING_DIM 必须是整数，当前 {raw_dim!r}") from exc
            if dim <= 0:
                raise ValueError(f"EMBEDDING_DIM 必须为正整数，当前 {dim}")

        chunk_size = int(os.getenv("CHUNK_SIZE", "500"))
        chunk_overlap = int(os.getenv("CHUNK_OVERLAP", "80"))
        top_k = int(os.getenv("RETRIEVE_TOP_K", "5"))

        if chunk_size <= 0:
            raise ValueError(f"CHUNK_SIZE 必须为正整数，当前 {chunk_size}")
        if not 0 <= chunk_overlap < chunk_size:
            raise ValueError(
                f"CHUNK_OVERLAP 必须满足 0 <= overlap < chunk_size，"
                f"当前 overlap={chunk_overlap}, size={chunk_size}"
            )
        if top_k <= 0:
            raise ValueError(f"RETRIEVE_TOP_K 必须为正整数，当前 {top_k}")

        return cls(
            database_url=os.getenv("DATABASE_URL", DEFAULT_DATABASE_URL),
            embedding_provider=provider,
            embedding_model=model,
            embedding_dim=dim,
            embedding_batch_size=int(os.getenv("EMBEDDING_BATCH_SIZE", "32")),
            embedding_max_seq_length=int(os.getenv("EMBEDDING_MAX_SEQ_LENGTH", "1024")),
            embedding_device=os.getenv("EMBEDDING_DEVICE") or None,
            openai_api_key=os.getenv("OPENAI_API_KEY") or None,
            openai_base_url=os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1"),
            deepseek_api_key=os.getenv("DEEPSEEK_API_KEY") or None,
            deepseek_base_url=os.getenv("DEEPSEEK_BASE_URL", DEFAULT_DEEPSEEK_BASE_URL),
            deepseek_model=os.getenv("DEEPSEEK_MODEL", DEFAULT_DEEPSEEK_MODEL).strip(),
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
            top_k=top_k,
        )
