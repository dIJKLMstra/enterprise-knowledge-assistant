# Architecture

## 一图流

用户
  → Agent loop（plan → tool call → observe → answer）
      ├─ tool: retrieve_docs（pgvector + ACL 过滤）
      ├─ tool: summarize（输出再过一遍权限）
      └─ guardrail: 每次 tool call 前校验用户 ACL

## 三层

- 内核：文档导入 → 切分 → embedding → pgvector → 检索 → 权限过滤 → 引用生成
- 外壳：Agent loop + tool registry，检索是其中一个 tool
- 护栏：权限是 tool 调用 guardrail，不是 RAG 后处理

## 当前进度

### W2（已完成）：内核最小链路

```
ingest ──► chunk ──► local bge-m3 (1024d) ──► pgvector
                                                 │
question ──► bge-m3 ──► cosine top-k ────────────┘
                             │
                             └──► DeepSeek 带引用生成 ──► 回答 + [n] 引用清单
```

落点：

- `ingest.py`：内容 hash + 向量参数 + chunker 版本共同构成「向量是否有效」的签名
- `embedding.py`：`local`（bge-m3）/ `fake` / `openai` 三种 provider，维度以模型为准
- `acl.py`：ACL 标签解析与可见性判定，fail-closed
- `retrieve.py`：只做检索；ACL 过滤在 SQL 的 WHERE 里，先于 LIMIT
- `generate.py`：prompt 约束 + 引用越界校验 + 拒答判定
- `ask.py`：端到端 CLI

**数据边界**：文档正文只在本机参与向量化，唯一离开机器的数据是
「检索到的片段 + 问题」送给生成模型。选型理由见 `docs/adr/0002-choose-bge-m3.md`。

权限过滤在 W2 已落地（见 `docs/adr/0003-filter-boundaries.md`）：
`documents.acl_tags` + SQL 层 `&&` 重叠过滤，先于 LIMIT。

### W3–4（未开始）：Agent 外壳 + 认证

- **认证**：`documents.acl_tags` 已有，但 API 层还没有身份来源。
  `/ask` 接入时必须从已验证的会话推导组，不能让客户端自己声明 `--groups`
- 检索升级为 tool registry 里的一个 tool
- guardrail 拦在 tool call 之前，而不是生成之后再做权限清洗
- 需要回答的问题：组继承（部门 → 子部门）、chunk 级权限是否需要冗余 ACL 列以支持索引
- 当前 ACL 是标签匹配，没有「用户 → 组」的映射表
