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
    -- 文档可见的组标签。空数组 = 无人可见（fail-closed）。
    -- 不参与向量签名：ACL 变了向量没变，不该触发重嵌。
    acl_tags           TEXT[]      NOT NULL DEFAULT '{}',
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

-- Existing Markdown and TXT citations keep their original chunk numbering.
ALTER TABLE chunks ADD COLUMN IF NOT EXISTS source_location TEXT;
ALTER TABLE chunks ADD COLUMN IF NOT EXISTS source_spans JSONB;
ALTER TABLE chunks ADD COLUMN IF NOT EXISTS page_number INTEGER;
ALTER TABLE documents ADD COLUMN IF NOT EXISTS pdf_data BYTEA;

CREATE INDEX IF NOT EXISTS chunks_document_id_idx ON chunks (document_id);

-- ACL 过滤是数组重叠（&&），GIN 是它的标准索引。
CREATE INDEX IF NOT EXISTS documents_acl_tags_idx ON documents USING GIN (acl_tags);

-- ---------- 服务层审计 ----------
-- 一次问答 = 一条 run + 若干 event。事件是 append-only：不给 UPDATE/DELETE 接口。
--
-- answer_text 默认不存（存 sha256）。理由见 README「答案正文不入库、仅存哈希」：
-- 答案里可能复述员工制度与客户信息，落盘等于把检索内容再复制一份到库里。
-- 需要回放演示时用 EKA_STORE_ANSWER_TEXT=1 显式开启，代价是正文进入备份与日志。

CREATE TABLE IF NOT EXISTS audit_runs (
    id                BIGSERIAL PRIMARY KEY,
    request_id        TEXT        NOT NULL UNIQUE,
    principal_name    TEXT        NOT NULL,
    principal_tags    TEXT[]      NOT NULL,
    question          TEXT        NOT NULL,
    -- ok | error：error 表示编排失败，此时 events 仍可能有部分记录
    status            TEXT        NOT NULL,
    error_message     TEXT,
    answer_text       TEXT,
    answer_sha256     TEXT,
    answer_chars      INTEGER,
    model             TEXT,
    refused           BOOLEAN     NOT NULL DEFAULT false,
    unsupported       BOOLEAN     NOT NULL DEFAULT false,
    cited_chunk_ids   INTEGER[]   NOT NULL DEFAULT '{}',
    latency_ms        DOUBLE PRECISION,
    prompt_tokens     INTEGER,
    completion_tokens INTEGER,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Existing rows have no reliable credential owner: leave NULL and deny HTTP access.
-- Idempotent migration for databases created before credential-scoped traces.
ALTER TABLE audit_runs ADD COLUMN IF NOT EXISTS credential_id TEXT;
ALTER TABLE audit_runs ADD COLUMN IF NOT EXISTS mode TEXT NOT NULL DEFAULT 'fixed';
ALTER TABLE audit_runs ADD COLUMN IF NOT EXISTS stop_reason TEXT;
-- NULL identifies historical runs without budget accounting.
ALTER TABLE audit_runs ADD COLUMN IF NOT EXISTS budget_tokens INTEGER;

CREATE TABLE IF NOT EXISTS audit_events (
    id         BIGSERIAL PRIMARY KEY,
    run_id     BIGINT      NOT NULL REFERENCES audit_runs (id) ON DELETE CASCADE,
    call_index INTEGER     NOT NULL,
    tool       TEXT        NOT NULL,
    decision   TEXT        NOT NULL,
    reason     TEXT        NOT NULL,
    -- 身份在同一 run 内不变，仍然冗余存一份：审计表要能独立回答
    -- 「这次调用是谁发起的」，不能要求 join 才能判断。
    principal_tags TEXT[]  NOT NULL,
    -- 参数快照、chunk id、引用映射等。用 JSONB 而不是拆列：
    -- 审计字段会随工具变化，拆列意味着每加一个字段就要迁移。
    payload    JSONB       NOT NULL DEFAULT '{}',
    elapsed_ms DOUBLE PRECISION NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS audit_runs_created_at_idx ON audit_runs (created_at DESC);
CREATE INDEX IF NOT EXISTS audit_events_run_id_idx ON audit_events (run_id);

CREATE TABLE IF NOT EXISTS reimbursement_tasks (
    id           UUID PRIMARY KEY,
    owner        TEXT NOT NULL,
    status       TEXT NOT NULL,
    revision     INTEGER NOT NULL DEFAULT 0,
    state        JSONB NOT NULL,
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS reimbursement_queue_idx
    ON reimbursement_tasks (updated_at, id) WHERE status = 'queued';

CREATE TABLE IF NOT EXISTS reimbursement_steps (
    task_id      UUID NOT NULL REFERENCES reimbursement_tasks (id),
    step         INTEGER NOT NULL,
    task_revision INTEGER NOT NULL,
    evidence     JSONB NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (task_id, step)
);

CREATE TABLE IF NOT EXISTS reimbursement_submissions (
    task_id      UUID PRIMARY KEY REFERENCES reimbursement_tasks (id),
    draft        JSONB NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
