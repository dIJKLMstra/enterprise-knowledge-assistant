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

## 当前阶段（W2）

只做内核最小链路，Agent loop 在 W3–4 加。
