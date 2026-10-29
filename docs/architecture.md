# Architecture

## 一图流

用户
  → 固定序列编排（`FIXED_SEQUENCE`，没有 planner）
      ├─ step 1: search_documents（pgvector + WHERE 前置 ACL）
      ├─ step 2: answer_with_citations（引用 ⊆ 上一次检索结果）
      └─ guardrail: 身份在工具入口绑定并全程透传，模型不能在参数里改
      └─ 两步共享一条轨迹：每次尝试（含被拒的）写一条 AuditEvent

## 三层

- 内核：文档导入 → 切分 → embedding → pgvector → 检索 → 权限过滤 → 引用生成
- 外壳：固定序列编排 + tool registry，检索是其中一个 tool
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

### W3（进行中）：Agent 外壳最小版

第一块已落地：工具层（`app/tools.py`），设计见 `docs/adr/0004-auditable-tool-calls.md`。

第二块已落地：固定序列编排（`app/orchestrator.py`）与带轨迹的 CLI（`app/agent.py`），
设计见 `docs/adr/0005-fixed-sequence-orchestration.md`。

```
调用方 ──► run_fixed_sequence ──► ToolRunner ──► search_documents     ──► retrieve()（ACL 在 WHERE）
                                            └──► answer_with_citations ──► generate（引用 ⊆ 检索结果）
                                            │
                                            └──► AuditEvent × N（两步共享，含被拒的）
```

- 两个工具，签名里没有任何 groups/principal 参数；身份只从 `ToolContext` 来
- 参数白名单：模型塞 `groups` → `invalid_args` 且不执行
- 引用封闭：`chunk_ids` 必须 ⊆ 上一次检索结果
- 硬上限 2 次调用；被拒的尝试也占预算
- 轨迹四组字段：输入 / 工具 / 输出 / 权限判定，JSON 可序列化，append-only
- 固定两步：`search_documents → answer_with_citations`，顺序是模块级常量
- 第二步的 `chunk_ids` 严格来自第一步输出；失败时异常对象带轨迹

**还没有的**：planner、自主重试、多轮记忆、HTTP 端点。序列固定，不由模型选。

### W3–4（未开始）：认证与 tool registry 扩展

- **认证**：`documents.acl_tags` 与工具层 guardrail 已就位，但 API 层还没有身份来源。
  `/ask` 接入时必须从已验证的会话推导组，不能让客户端自己声明
- 工具层扩成 registry（加工具时要同步更新参数白名单，这是有意的摩擦）
- guardrail 拦在 tool call 之前，而不是生成之后再做权限清洗
- 需要回答的问题：组继承（部门 → 子部门）、chunk 级权限是否需要冗余 ACL 列以支持索引
- 当前 ACL 是标签匹配，没有「用户 → 组」的映射表
