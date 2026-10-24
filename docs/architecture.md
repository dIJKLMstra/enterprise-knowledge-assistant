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
- `retrieve.py`：只做检索；`_ACL_CLAUSE` 是 W3 权限过滤的插入点
- `generate.py`：prompt 约束 + 引用越界校验 + 拒答判定
- `ask.py`：端到端 CLI

**数据边界**：文档正文只在本机参与向量化，唯一离开机器的数据是
「检索到的片段 + 问题」送给生成模型。选型理由见 `docs/adr/0002-choose-bge-m3.md`。

### W3–4（未开始）：Agent 外壳 + 权限护栏

- `documents` 增加 ACL 维度，`retrieve.py` 的 `_ACL_CLAUSE` 换成真实的可见性过滤
- 检索升级为 tool registry 里的一个 tool
- guardrail 拦在 tool call 之前，而不是生成之后再做权限清洗
- 需要回答的问题：chunk 级的权限继承（document → chunk 是否需要冗余 ACL 列以支持索引）
