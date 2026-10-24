-- pgvector 最小内核 schema
-- 维度占位符 {{EMBEDDING_DIM}} 由 app/db.py 在运行时替换。

CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS documents (
    id                 BIGSERIAL PRIMARY KEY,
    source_path        TEXT        NOT NULL UNIQUE,
    content_hash       TEXT        NOT NULL,
    title              TEXT,
    byte_size          INTEGER     NOT NULL,
    -- 派生数据的全部前提条件：任何一项变了，旧向量/旧切分就失效
    embedding_provider TEXT        NOT NULL,
    embedding_model    TEXT        NOT NULL,
    embedding_dim      INTEGER     NOT NULL,
    chunk_size         INTEGER     NOT NULL,
    chunk_overlap      INTEGER     NOT NULL,
    -- 实际生效的模型输入上限（token）。它决定长块是否被截断，所以同样是向量有效性的前提；
    -- fake/openai 等与长度无关的 provider 记 0。
    max_seq_length     INTEGER     NOT NULL DEFAULT 0,
    chunker_version    INTEGER     NOT NULL,
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS chunks (
    id           BIGSERIAL PRIMARY KEY,
    document_id  BIGINT      NOT NULL REFERENCES documents (id) ON DELETE CASCADE,
    chunk_index  INTEGER     NOT NULL,
    content      TEXT        NOT NULL,
    char_count   INTEGER     NOT NULL,
    embedding    vector({{EMBEDDING_DIM}}) NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (document_id, chunk_index)
);

CREATE INDEX IF NOT EXISTS chunks_document_id_idx ON chunks (document_id);
