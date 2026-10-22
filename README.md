# enterprise-knowledge-assistant

企业知识助手。当前阶段只做内核最小链路（W2）：

**文档导入 → 切分 → embedding → pgvector 入库**

检索与带引用生成属于下一阶段（见 `docs/architecture.md`）。

## 目录

```
app/
  config.py     环境变量与默认值
  chunking.py   文本切分（字符数 + 句子边界 + 重叠 + 硬切兜底）
  embedding.py  embedding provider（fake / openai / local）
  db.py         连接、schema 管理
  ingest.py     导入 CLI
sql/schema.sql  documents / chunks（含向量与切分参数）
data/samples/   样例文档
scripts/        探针与库状态检查
tests/          单元测试（无需数据库）+ 数据库集成测试（默认跳过）
```

## 数据模型

`documents` 除了文件名与内容 hash，还记录 `embedding_provider / embedding_model /
embedding_dim / chunk_size / chunk_overlap`。这些参数任何一项变化，`ingest` 都会自动
重切重嵌 —— 否则「内容没变」会被误判成「向量仍然有效」，库里就会残留用旧模型或
`fake` 生成的向量。

`source_path` 统一相对项目根目录计算（例如 `data/samples/hr-leave-policy.md`），
所以从哪个子目录扫描都不会重复入库。

`documents.chunker_version` 记录切分算法版本。算法行为改动时递增 `CHUNKER_VERSION`，
已入库文档会自动重切，不会出现「库里还是旧块边界」的情况。

## 前置条件

- Docker Desktop 已启动
- Python 3.11

## 快速开始

```bash
# 1. 启动 pgvector
docker compose up -d

# 2. 安装依赖（venv 已存在）
.venv/bin/pip install -r requirements.txt

# 3. 配置
cp .env.example .env      # 然后填 OPENAI_API_KEY

# 4. 只切分、不写库
.venv/bin/python -m app.ingest data/samples --provider fake --dry-run

# 5. 真正入库
.venv/bin/python -m app.ingest data/samples

# 6. 重复执行会跳过未变化的文件
.venv/bin/python -m app.ingest data/samples

# 7. 看库里到底有什么
.venv/bin/python -m scripts.check_db
```

导入自己的文档：

```bash
.venv/bin/python -m app.ingest path/to/docs
```

目前只支持 `.md` / `.markdown` / `.txt`（UTF-8，允许 BOM）。非 UTF-8 文件会直接
报错而不是静默转成乱码。PDF、DOCX 需要额外的解析层。

## Embedding provider

- **`openai`**：生产用，真实语义向量。需要 `OPENAI_API_KEY`，可用 `OPENAI_BASE_URL`
  指向兼容网关。支持 429/5xx 指数退避重试。
- **`fake`**：仅验证链路，**没有真实语义能力**。它是字符 bigram 哈希，相似文本得分
  略高，但不要用它评估检索质量。
- **`local`**：sentence-transformers 本地模型，数据不出内网。需
  `pip install sentence-transformers`。**维度由模型决定，`EMBEDDING_DIM` 被忽略。**

**DeepSeek 没有 embedding API**，现有的 DeepSeek key 只能用于生成，不能生成向量。

### 从 fake 切到真实模型

```bash
# 先清掉 fake 向量，再用真实模型重建（dim 相同也必须 reset 语义上的重嵌）
.venv/bin/python -m app.ingest data/samples --provider openai --force
```

`--force` 会强制重嵌；不加也可以，因为 provider 变了会被判定为「向量参数变化」而自动
重嵌。真正的维度变化（例如 1536 → 1024）才需要 `--reset` 重建表：

```bash
EMBEDDING_DIM=1024 .venv/bin/python -m app.ingest data/samples --reset
```

`--reset` 的 DROP 与 CREATE 在同一个事务里，中途失败会整体回滚，不会出现「库已清空但
表没建起来」。维度超过 2000 时 HNSW 索引无法建立，会在清库之前就报错，可加 `--no-index`。

## 常用开关

- `--force` 内容未变也重嵌
- `--reset` 删表重建（同一事务，失败回滚）
- `--no-index` 不建向量索引（维度 > 2000 时）
- `--prune` 删除本次扫描中已不存在的文档（只允许目录 target，先打印清单）
- `--dry-run` 只切分统计

## 生命周期

- 文件内容变了 → 自动重切重嵌（`updated`）
- 文件被清空 → 已有记录自动删除（`removed`）
- 文件被删除 → 加 `--prune` 后删除，否则旧记录会继续参与检索
- embedding 模型/维度/切分参数变了 → 自动重切重嵌

## 测试

```bash
# 单元测试（不需要数据库）
.venv/bin/python -m unittest discover -s tests -v

# 加上数据库集成测试（会在临时 schema 里建表并清理）
EKA_TEST_DATABASE_URL=postgresql://eka:eka@127.0.0.1:5432/eka \
  .venv/bin/python -m unittest discover -s tests -v
```

## 已知限制

- 导入是单进程同步的，大目录会慢
- 没有 ACL / 权限字段（架构里规划在 W3 的 guardrail）
- 没有增量监听，只能手动重跑
- PDF/DOCX 未支持
- fake provider 产出的向量不能用于任何效果评估
