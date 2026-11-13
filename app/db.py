"""数据库连接与 schema 管理。"""

from __future__ import annotations

import re
from pathlib import Path

import psycopg

SCHEMA_PATH = Path(__file__).resolve().parent.parent / "sql" / "schema.sql"

# pgvector 的 hnsw / ivfflat 索引维度上限
MAX_INDEX_DIM = 2000
VECTOR_INDEX_NAME = "chunks_embedding_idx"

REQUIRED_DOCUMENT_COLUMNS = {
    "source_path",
    "content_hash",
    "title",
    "byte_size",
    "embedding_provider",
    "embedding_model",
    "embedding_dim",
    "chunk_size",
    "chunk_overlap",
    "max_seq_length",
    "chunker_version",
    "acl_tags",
    "updated_at",
}


class SchemaError(RuntimeError):
    """schema 与当前配置不兼容，需要人工处理。"""


def connect(database_url: str, **kwargs) -> psycopg.Connection:
    return psycopg.connect(database_url, **kwargs)


def _table_exists(conn: psycopg.Connection, table: str) -> bool:
    # 显式限定 current_schema()，否则 search_path 里 public 的同名表会被误认
    return conn.execute(
        "SELECT to_regclass(quote_ident(current_schema()) || '.' || quote_ident(%s)) "
        "IS NOT NULL",
        (table,),
    ).fetchone()[0]


def existing_dim(conn: psycopg.Connection) -> int | None:
    if not _table_exists(conn, "chunks"):
        return None
    row = conn.execute(
        """
        SELECT format_type(atttypid, atttypmod)
        FROM pg_attribute
        WHERE attrelid = to_regclass(quote_ident(current_schema()) || '.chunks')
          AND attname = 'embedding' AND NOT attisdropped
        """
    ).fetchone()
    if row is None:
        return None
    match = re.search(r"\((\d+)\)", row[0] or "")
    return int(match.group(1)) if match else None


def _missing_document_columns(conn: psycopg.Connection) -> set[str]:
    if not _table_exists(conn, "documents"):
        return set()
    rows = conn.execute(
        """
        SELECT column_name FROM information_schema.columns
        WHERE table_name = 'documents' AND table_schema = current_schema()
        """
    ).fetchall()
    return REQUIRED_DOCUMENT_COLUMNS - {row[0] for row in rows}


def _statements(sql: str) -> list[str]:
    """按分号拆成单条语句，避免依赖 psycopg 的多语句隐式契约。"""
    lines = [line for line in sql.splitlines() if not line.strip().startswith("--")]
    return [part.strip() for part in "\n".join(lines).split(";") if part.strip()]


def ensure_schema(
    conn: psycopg.Connection,
    dim: int,
    *,
    reset: bool = False,
    with_index: bool = True,
) -> None:
    """建表；reset 时先删后建，两者在同一事务内，失败自动回滚。"""
    if dim <= 0:
        raise SchemaError(f"embedding 维度必须为正整数，当前 {dim}")
    if with_index and dim > MAX_INDEX_DIM:
        raise SchemaError(
            f"pgvector 的 HNSW 索引最多支持 {MAX_INDEX_DIM} 维，当前 {dim} 维。"
            "请改用更小的 EMBEDDING_DIM（如 text-embedding-3-large 传 dimensions=1024），"
            "或用 --no-index 先不建向量索引。"
        )

    # 破坏性操作之前先做只读检查，把可预见的错误挡在 DROP 之前。
    if not reset:
        current = existing_dim(conn)
        if current is not None and current != dim:
            conn.rollback()
            raise SchemaError(
                f"数据库 chunks.embedding 维度为 {current}，但当前配置是 {dim}。"
                "换 embedding 模型时需要用 --reset 重建表。"
            )
        missing = _missing_document_columns(conn)
        if missing:
            conn.rollback()
            raise SchemaError(
                f"documents 表缺少列 {sorted(missing)}（旧版 schema）。请用 --reset 重建表。"
            )
    conn.rollback()

    sql = SCHEMA_PATH.read_text(encoding="utf-8").replace("{{EMBEDDING_DIM}}", str(dim))
    statements = _statements(sql)
    if with_index:
        statements.append(
            f"CREATE INDEX IF NOT EXISTS {VECTOR_INDEX_NAME} "
            "ON chunks USING hnsw (embedding vector_cosine_ops)"
        )

    # DDL 在 PostgreSQL 里是事务性的：DROP 与 CREATE 放在一起，
    # 中途失败会整体回滚，不会留下“库已清空但表没建起来”的状态。
    try:
        with conn.transaction():
            if reset:
                conn.execute("DROP TABLE IF EXISTS chunks")
                conn.execute("DROP TABLE IF EXISTS documents")
            for statement in statements:
                conn.execute(statement)
    except psycopg.Error as exc:
        raise SchemaError(f"建表失败（已回滚）: {exc}") from exc

    # --no-index 只是“不建索引”，不会删除已有索引：索引缺失只会拖慢检索，
    # 而误删用户手工建的索引是不可预期的副作用。


def format_vector(vector: list[float]) -> str:
    """pgvector 接受的字面量格式，避免额外依赖 pgvector-python。"""
    return "[" + ",".join(f"{value:.8f}" for value in vector) + "]"
