# ADR 0001: 选用 pgvector

## 状态
已接受（2026-10-17）

## 背景
需要向量检索，候选：pgvector / Milvus / Chroma / Pinecone。

## 决策
选 pgvector。

## 理由
- 单机数据量够用（企业知识库初期 10 万级 chunk）
- ACL 过滤可以直接和业务表 join，不用跨系统同步权限
- 已有 Postgres 运维经验，运维成本低

## 代价
- 大规模召回性能不如专用向量库
- 先接受，数据量上来再评估迁移
