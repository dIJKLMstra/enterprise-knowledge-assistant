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


@dataclass(frozen=True)
class Settings:
    database_url: str
    embedding_provider: str
    embedding_model: str
    embedding_dim: int
    openai_api_key: str | None
    openai_base_url: str
    chunk_size: int
    chunk_overlap: int

    @classmethod
    def from_env(cls) -> "Settings":
        provider = os.getenv("EMBEDDING_PROVIDER", "openai").strip().lower()
        model = os.getenv("EMBEDDING_MODEL", "text-embedding-3-small").strip()
        dim = int(os.getenv("EMBEDDING_DIM", "1536"))
        chunk_size = int(os.getenv("CHUNK_SIZE", "500"))
        chunk_overlap = int(os.getenv("CHUNK_OVERLAP", "80"))

        if chunk_size <= 0:
            raise ValueError(f"CHUNK_SIZE 必须为正整数，当前 {chunk_size}")
        if not 0 <= chunk_overlap < chunk_size:
            raise ValueError(
                f"CHUNK_OVERLAP 必须满足 0 <= overlap < chunk_size，"
                f"当前 overlap={chunk_overlap}, size={chunk_size}"
            )

        return cls(
            database_url=os.getenv("DATABASE_URL", DEFAULT_DATABASE_URL),
            embedding_provider=provider,
            embedding_model=model,
            embedding_dim=dim,
            openai_api_key=os.getenv("OPENAI_API_KEY") or None,
            openai_base_url=os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1"),
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
        )
