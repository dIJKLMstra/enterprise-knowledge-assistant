"""向量检索：query → embedding → pgvector cosine 排序 → 带出处的结果。

ACL 的位置在这里就留出来了：W3 会在 `_ACL_CLAUSE` 处插入按用户可见文档过滤，
而不是让 RAG 生成完再去做权限后处理（见 docs/architecture.md 的护栏原则）。
"""

from __future__ import annotations

from dataclasses import dataclass

import psycopg
from psycopg.rows import dict_row

from .db import format_vector
from .embedding import Embedder

# 预留：W3 的 ACL 过滤会替换成 join doc_acl 的真实条件。
# 保持为常量是为了让「权限是检索的前置条件」在代码里显式可见。
_ACL_CLAUSE = "TRUE"


class RetrievalError(RuntimeError):
    """检索阶段的可操作错误（目前主要是维度与库不一致）。"""


@dataclass(frozen=True)
class RetrievedChunk:
    chunk_id: int
    document_id: int
    source_path: str
    title: str | None
    chunk_index: int
    content: str
    score: float

    @property
    def label(self) -> str:
        """引用里给人看的短标签。"""
        name = self.source_path.rsplit("/", 1)[-1]
        return f"{name}#{self.chunk_index}"


def retrieve(
    conn,
    embedder: Embedder,
    query: str,
    *,
    top_k: int = 5,
    min_score: float | None = 0.0,
) -> list[RetrievedChunk]:
    """按 cosine 相似度取 top_k。

    score = 1 - cosine_distance，范围 [-1, 1]，越大越相似。
    排序与 score 用的是同一个 `<=>` 操作符，所以两者严格同调。

    `top_k` 是「最多取多少条」，不是「一定返回多少条」：
    `min_score` 在 LIMIT 之后过滤（精炼而非补足）。这是故意的：
    宁可返回 3 条高相关的，也不拿 2 条不相关的凑满 5 条。
    过滤后为空时由调用方走拒答分支，而不是拖一堆噪声去生成。
    """
    query = query.strip()
    if not query:
        return []
    if top_k <= 0:
        return []

    vector = embedder.embed([query])[0]
    literal = format_vector(vector)
    with conn.cursor(row_factory=dict_row) as cur:
        try:
            rows = cur.execute(
                f"""
                SELECT c.id              AS chunk_id,
                       c.document_id     AS document_id,
                       d.source_path     AS source_path,
                       d.title           AS title,
                       c.chunk_index     AS chunk_index,
                       c.content         AS content,
                       1 - (c.embedding <=> %s::vector) AS score
                FROM chunks c
                JOIN documents d ON d.id = c.document_id
                WHERE {_ACL_CLAUSE}
                ORDER BY c.embedding <=> %s::vector
                LIMIT %s
                """,
                (literal, literal, top_k),
            ).fetchall()
        except psycopg.errors.DataException as exc:
            # 典型场景：换了 embedding 模型但忘了重新入库。
            # 原样抛出去只会得到「expected 1024 dimensions, not 1536」或
            # 「different vector dimensions ...」，看不出下一步该做什么。
            message = str(exc).lower()
            if "dimension" in message:
                raise RetrievalError(
                    f"库中向量维度与当前模型不一致（{exc}）。"
                    f"当前 query 向量是 {len(vector)} 维。"
                    " 换模型后需要先重新入库："
                    "`.venv/bin/python -m app.ingest <路径> --reset`。"
                ) from exc
            raise

    results = [RetrievedChunk(**row) for row in rows]
    if min_score is None:
        return results
    return [item for item in results if item.score >= min_score]


def describe(results: list[RetrievedChunk]) -> str:
    """给 CLI / 日志用的可读清单。"""
    if not results:
        return "（无命中）"
    lines = []
    for rank, item in enumerate(results, start=1):
        snippet = " ".join(item.content.split())[:60]
        lines.append(f"  [{rank}] {item.label:<32} score={item.score:.4f}  {snippet}")
    return "\n".join(lines)
