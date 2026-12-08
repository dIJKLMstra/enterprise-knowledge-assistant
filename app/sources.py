"""Links to the exact indexed passage used in an answer."""

from __future__ import annotations

import json
from base64 import b64encode
from hashlib import sha256

from .pdf import page_png
from .retrieve import RetrievedChunk


def _digest(text: str) -> str:
    return sha256(text.encode("utf-8")).hexdigest()


def _passage_version(content: str, location: str | None, revision: str | None, spans: list | None) -> str:
    if spans is not None:
        return _digest(json.dumps([revision, location, content, spans], sort_keys=True, ensure_ascii=False))
    # Existing indexed chunks keep their original URL until reimported.
    if revision is not None:
        return _digest(f"{revision}\0{location}\0{content}")
    return _digest(content if location is None else location + "\0" + content)


def source_url(chunk: RetrievedChunk) -> str:
    # The full indexed path distinguishes same-named files without disclosing local paths.
    version = _passage_version(chunk.content, chunk.source_location, chunk.pdf_revision, chunk.source_spans)
    return f"/v1/sources/{_digest(chunk.source_path)}/{chunk.chunk_index}?version={version}"


def read_source(conn, source_key: str, chunk_index: int, version: str, tags: tuple[str, ...], page: int | None = None) -> dict | None:
    row = conn.execute(
        """
        SELECT d.source_path, d.title, c.content, c.source_location, c.page_number,
               CASE WHEN c.page_number IS NOT NULL THEN d.content_hash END, d.pdf_data, c.source_spans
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
    path, title, content, location, page_number, revision, pdf_data, spans = row
    if _passage_version(content, location, revision, spans) != version:
        return None
    passage = {
        "source": path.rsplit("/", 1)[-1],
        "title": title,
        "chunk_index": chunk_index,
        "content": content,
        "source_location": location,
    }
    if spans:
        passage["parts"] = [
            {"location": span["location"], "text": content[span["start"]:span["end"]],
             "page_number": span["page_number"]}
            for span in spans
        ]
    pages = list(dict.fromkeys(span["page_number"] for span in spans or [] if span["page_number"]))
    if page is not None:
        if page not in (pages or [page_number]):
            return None
        page_number = page
    if page_number is not None:
        passage["pages"] = pages or [page_number]
        passage["page_number"] = page_number
        passage["page_png"] = b64encode(page_png(pdf_data, page_number)).decode("ascii")
    return passage
