"""开发期用的库状态检查脚本：python -m scripts.check_db"""

from __future__ import annotations

import os
import sys

import psycopg

url = os.getenv("DATABASE_URL", "postgresql://eka:eka@127.0.0.1:5432/eka")

with psycopg.connect(url) as conn:
    docs = conn.execute("SELECT count(*) FROM documents").fetchone()[0]
    chunks = conn.execute("SELECT count(*) FROM chunks").fetchone()[0]
    dim = conn.execute(
        "SELECT format_type(atttypid, atttypmod) FROM pg_attribute "
        "WHERE attrelid = 'chunks'::regclass AND attname = 'embedding'"
    ).fetchone()
    print(f"documents={docs} chunks={chunks} embedding_type={dim[0] if dim else '-'}")

    for row in conn.execute(
        "SELECT source_path, embedding_provider, embedding_model, embedding_dim, "
        "chunk_size, chunk_overlap, max_seq_length, acl_tags FROM documents ORDER BY id"
    ).fetchall():
        print("  ", row)

    for row in conn.execute(
        "SELECT d.source_path, count(*), min(c.char_count), max(c.char_count) "
        "FROM chunks c JOIN documents d ON d.id = c.document_id "
        "GROUP BY 1 ORDER BY 1"
    ).fetchall():
        print(f"   {row[0]:<40} chunks={row[1]} chars={row[2]}-{row[3]}")

sys.exit(0)
