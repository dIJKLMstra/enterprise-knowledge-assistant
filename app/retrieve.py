"""向量检索：query → embedding → pgvector cosine 排序 → 带出处的结果。

ACL 在 SQL 的 WHERE 中过滤，先于排序后的 LIMIT；生成只接收可见片段。
"""

from __future__ import annotations

from dataclasses import dataclass

import psycopg
from psycopg.rows import dict_row

from .acl import DEFAULT_PRINCIPAL_TAGS, normalize_tags
from .db import format_vector
from .embedding import Embedder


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
    acl_tags: tuple[str, ...] = ()
    source_location: str | None = None
    pdf_revision: str | None = None
    source_spans: list[dict] | None = None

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
    principal_tags: tuple[str, ...] | list[str] | None,
) -> list[RetrievedChunk]:
    """按 cosine 相似度取 top_k，**只返回调用方有权限看到的文档**。

    score = 1 - cosine_distance，范围 [-1, 1]，越大越相似。
    排序与 score 用的是同一个 `<=>` 操作符，所以两者严格同调。

    `top_k` 是「最多取多少条」，不是「一定返回多少条」：
    `min_score` 在 LIMIT 之后过滤（精炼而非补足）。这是故意的：
    宁可返回 3 条高相关的，也不拿 2 条不相关的凑满 5 条。
    过滤后为空时由调用方走拒答分支，而不是拖一堆噪声去生成。

    ACL 与 `min_score` 的地位不同：ACL 在 SQL 的 WHERE 里，**先于 LIMIT**。
    否则会先取全库 top-k 再在内存里剔除无权限的，结果是
    「有权限但排名靠后的文档被挤掉」—— 用户看到的不是自己能看到的最优结果。

    `principal_tags` 没有默认值，必须显式传入：默认成 None 会让「忘了传身份」在
    类型层面看不出来，结果是静默降级成 public-only。显式传 None 仍然允许，
    语义是「调用方明确表示没有身份」→ 只有 public；要表达「什么都看不到」
    请传空元组。

    显式空元组直接返回空，连查询都不发（空身份没有任何命中可言）。
    """
    query = query.strip()
    if not query:
        return []
    if top_k <= 0:
        return []

    tags = normalize_tags(principal_tags) if principal_tags is not None else DEFAULT_PRINCIPAL_TAGS
    if not tags:
        return []

    vector = embedder.embed([query])[0]
    literal = format_vector(vector)
    with conn.cursor(row_factory=dict_row) as cur:
        try:
            rows = cur.execute(
                """
                SELECT c.id              AS chunk_id,
                       c.document_id     AS document_id,
                       d.source_path     AS source_path,
                       d.title           AS title,
                       c.chunk_index     AS chunk_index,
                       c.content         AS content,
                       c.source_location AS source_location,
                       c.source_spans    AS source_spans,
                       CASE WHEN c.page_number IS NOT NULL THEN d.content_hash END AS pdf_revision,
                       d.acl_tags        AS acl_tags,
                       1 - (c.embedding <=> %s::vector) AS score
                FROM chunks c
                JOIN documents d ON d.id = c.document_id
                WHERE d.acl_tags && %s::text[]
                ORDER BY c.embedding <=> %s::vector
                LIMIT %s
                """,
                (literal, list(tags), literal, top_k),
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
