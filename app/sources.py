"""Links to the exact indexed passage used in an answer."""

from __future__ import annotations

from hashlib import sha256

from .retrieve import RetrievedChunk


def _digest(text: str) -> str:
    return sha256(text.encode("utf-8")).hexdigest()


def source_url(chunk: RetrievedChunk) -> str:
    # The full indexed path distinguishes same-named files without disclosing local paths.
    return f"/v1/sources/{_digest(chunk.source_path)}/{chunk.chunk_index}?version={_digest(chunk.content)}"


def read_source(conn, source_key: str, chunk_index: int, version: str, tags: tuple[str, ...]) -> dict | None:
    row = conn.execute(
        """
        SELECT d.source_path, d.title, c.content
        FROM documents d
        JOIN chunks c ON c.document_id = d.id
        WHERE sha256(convert_to(d.source_path, 'UTF8')) = %s
          AND d.acl_tags && %s::text[]
          AND c.chunk_index = %s
        """,
        (bytes.fromhex(source_key), list(tags), chunk_index),
    ).fetchone()
    if row is None:
        return None
    path, title, content = row
    if _digest(content) != version:
        return None
    return {
        "source": path.rsplit("/", 1)[-1],
        "title": title,
        "chunk_index": chunk_index,
        "content": content,
    }
