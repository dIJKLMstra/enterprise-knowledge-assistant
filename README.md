# enterprise-knowledge-assistant

企业知识助手。当前阶段（W2）打通内核最小链路：

**文档导入 → 切分 → 本地 embedding → pgvector 入库 → 检索 → 带引用生成**

向量化走**本地 bge-m3**，文档正文不出机器；只有「根据检索到的片段组织回答」
这一步调用生成模型（DeepSeek）。选型理由见 `docs/adr/0002-choose-bge-m3.md`。

## 目录

```
app/
  config.py     环境变量与默认值
  chunking.py   文本切分（字符数 + 句子边界 + 重叠 + 硬切兜底）
  embedding.py  embedding provider（local=bge-m3 / fake / openai）
  db.py         连接、schema 管理、维度守卫
  ingest.py     导入 CLI
  retrieve.py   向量检索（ACL 过滤的落点）
  generate.py   带引用生成 + 引用校验 + 抽取式兜底
  ask.py        端到端问答 CLI
sql/schema.sql  documents / chunks（含向量与切分参数）
data/samples/   样例文档
docs/adr/       技术决策记录
scripts/        探针与库状态检查
tests/          单元测试（无需数据库/无需模型）+ 集成测试（默认跳过）
```

## 数据模型

`documents` 除了文件名与内容 hash，还记录 `embedding_provider / embedding_model /
embedding_dim / chunk_size / chunk_overlap / max_seq_length / chunker_version`。这些参数任何
一项变化，`ingest` 都会自动重切重嵌 —— 否则「内容没变」会被误判成「向量仍然有效」，
库里就会残留用旧模型或 `fake` 生成的向量。

`max_seq_length` 看着像调优参数，其实是正确性问题：它决定超过上限的块会不会被截断。
500 字符的中文块约 503 token，如果真的把上限从 1024 调到 256，长块的向量就变了。
不纳入签名的话，库里会同时存在「按 1024 算的向量」和「按 256 算的向量」，而且谁也看不出来。

`source_path` 统一相对项目根目录计算（例如 `data/samples/hr-leave-policy.md`），
所以从哪个子目录扫描都不会重复入库。

`documents.chunker_version` 记录切分算法版本。算法行为改动时递增 `CHUNKER_VERSION`，
已入库文档会自动重切，不会出现「库里还是旧块边界」的情况。

## 前置条件

- Docker Desktop 已启动
- Python 3.11
- 首次使用需要一个能下载 HuggingFace 模型的网络（约 2GB）

## 快速开始

```bash
# 1. 启动 pgvector
docker compose up -d

# 2. 安装依赖
.venv/bin/pip install -r requirements.txt          # 只有 fake/openai 才够
.venv/bin/pip install -r requirements-local.txt    # bge-m3 需要（torch + sentence-transformers）

# 3. 配置
cp .env.example .env      # 默认 EMBEDDING_PROVIDER=local，EMBEDDING_DIM 留空

# 4. 下载 bge-m3（国内走镜像）
HF_ENDPOINT=https://hf-mirror.com \
  .venv/bin/python -c "from sentence_transformers import SentenceTransformer as S; S('BAAI/bge-m3')"

# 5. 只切分、不写库
.venv/bin/python -m app.ingest data/samples --dry-run

# 6. 真正入库（首次会加载 2GB 模型，耐心等）
.venv/bin/python -m app.ingest data/samples

# 7. 重复执行会跳过未变化的文件
.venv/bin/python -m app.ingest data/samples

# 8. 看库里到底有什么
.venv/bin/python -m scripts.check_db

# 9. 一条 query 端到端：检索 → 带引用回答
.venv/bin/python -m app.ask "员工年假怎么计算"
```

导入自己的文档：

```bash
.venv/bin/python -m app.ingest path/to/docs
```

目前只支持 `.md` / `.markdown` / `.txt`（UTF-8，允许 BOM）。非 UTF-8 文件会直接
报错而不是静默转成乱码。PDF、DOCX 需要额外的解析层。

## Embedding provider

- **`local`（默认）**：`BAAI/bge-m3`，1024 维，约 2GB，纯本地推理。
  需要 `pip install -r requirements-local.txt`。
- **`fake`**：仅验证链路，**没有真实语义能力**。字符 bigram 哈希，不要用它评估检索质量。
- **`openai`**：备用档位。会把文档正文发到外部 API，与「数据不出内网」冲突，
  不建议在正式环境使用。

**DeepSeek 没有 embedding API**，它的 key 在本项目里只用于生成，不产生向量。

### 维度以模型为准

`EMBEDDING_DIM` 留空表示「维度由模型决定」，这是 local 的推荐配置。
如果填了与模型不符的值（例如拿旧的 `1536` 配 bge-m3），导入会直接报错：

```
模型 BAAI/bge-m3 的向量维度是 1024，但当前 EMBEDDING_DIM=1536。
local provider 的维度由模型决定：删掉 EMBEDDING_DIM 或改成一致的值。
```

不静默截断、不补零 —— 维度错了就是错了。

### 环境变量

```
EMBEDDING_PROVIDER=local
EMBEDDING_MODEL=BAAI/bge-m3          # 也可指向本地目录
HF_HUB_OFFLINE=1                    # 可选：强制完全离线（缓存已有时默认就不查网络）
EMBEDDING_DIM=                       # 留空 = 由模型决定
EMBEDDING_BATCH_SIZE=32
EMBEDDING_MAX_SEQ_LENGTH=1024        # 500 字符纯中文约 503 token，512 太贴边
EMBEDDING_DEVICE=cpu                 # 有 MPS/CUDA 时可以覆盖
```

## 从 fake 切到 bge-m3：强制重嵌的实测

切换不是「改一行配置」：维度从 1536 变成 1024，表结构必须重建。
下面是本机（Intel Mac CPU、16G 内存）上的真实执行记录。

### 1. 切换前：库里是 fake 向量

```
$ .venv/bin/python -m scripts.check_db
documents=3 chunks=7 embedding_type=vector(1536)
   ('data/samples/expense-policy.md', 'fake', 'text-embedding-3-small', 1536, 500, 80, 0)
   ('data/samples/hr-leave-policy.md', 'fake', 'text-embedding-3-small', 1536, 500, 80, 0)
   ('data/samples/it-security.md', 'fake', 'text-embedding-3-small', 1536, 500, 80, 0)
```

输出依次为 source_path / provider / model / dim / chunk_size / chunk_overlap /
max_seq_length。fake 与长度无关，所以最后一列是 0。

### 2. 幂等性：内容与参数都没变 → 跳过

```
$ .venv/bin/python -m app.ingest data/samples --provider fake
  data/samples/expense-policy.md                  2 chunks  skipped  内容与向量参数均未变化
  data/samples/hr-leave-policy.md                 3 chunks  skipped  内容与向量参数均未变化
  data/samples/it-security.md                     2 chunks  skipped  内容与向量参数均未变化
```

这条是前提：如果连 skipped 都做不到，后面的 updated 就说明不了任何问题。

顺带一提，第一次跑时库里报的是 `updated`，原因不是内容变了，而是 `CHUNKER_VERSION`
从 1 升到了 2（`chunker=v1 → v2`）。**切分算法版本变化也会让旧块失效**，
这正是 `chunker_version` 参与签名的意义。

### 3. 维度守卫：不加 `--reset` 会被拦住

```
$ .venv/bin/python -m app.ingest data/samples
错误: 数据库 chunks.embedding 维度为 1536，但当前配置是 1024。换 embedding 模型时需要用 --reset 重建表。
```

拦住发生在 DROP **之前** —— 只读检查先跑，破坏性操作后跑。此时再查库，35 条记录原文完好。

### 4. 重建并重嵌

```
$ .venv/bin/python -m app.ingest data/samples --reset
embedding: local:BAAI/bge-m3 (dim=1024)
切分: size=500 overlap=80 (chunker v2) | max_seq=1024
文件: 3 个，来自 .../data/samples
  data/samples/expense-policy.md                  2 chunks  inserted
  data/samples/hr-leave-policy.md                 3 chunks  inserted
  data/samples/it-security.md                     2 chunks  inserted

完成: inserted 3 | 数据库现有 documents=3 chunks=7

real    0m27.832s
```

3 篇文档 / 7 个 chunk 一共 33 秒，其中约 8 秒是模型冷加载。
按每篇千字估算，几百篇文档在分钟级，符合预期。

### 5. 切换后：向量来自本地模型

```
$ .venv/bin/python -m scripts.check_db
documents=3 chunks=7 embedding_type=vector(1024)
   ('data/samples/expense-policy.md', 'local', 'BAAI/bge-m3', 1024, 500, 80, 1024)
   ('data/samples/hr-leave-policy.md', 'local', 'BAAI/bge-m3', 1024, 500, 80, 1024)
   ('data/samples/it-security.md', 'local', 'BAAI/bge-m3', 1024, 500, 80, 1024)
```

（最后一列就是 `max_seq_length`。）

`provider / model / dim` 三项同时变了，表也从 `vector(1536)` 变成 `vector(1024)`。
再跑一次 `ingest` 仍然是 `skipped 3` —— 新签名稳定，不会反复重嵌。

### 参数变化但维度不变的情况

如果只是换模型但维度相同（例如 bge-m3 换另一个 1024 维模型），不需要 `--reset`：
`provider/model` 变了会让签名不匹配，自动走 `updated` 重嵌。

```bash
.venv/bin/python -m app.ingest data/samples --model /path/to/other-1024-model
```

`--force` 则用于「参数和内容都没变，但就是不信任现有向量」的场景
（本 README 的最终产物就是用 `--force` 重新生成的）：

```
$ .venv/bin/python -m app.ingest data/samples --force
  data/samples/expense-policy.md                  2 chunks  updated  仅派生参数变化: local/BAAI/bge-m3 dim=1024 size=500 overlap=80 chunker=v2
完成: updated 3 | 数据库现有 documents=3 chunks=7
```

### 关于显存/内存与 token 上限

- 500 个纯中文字的 token 数是 **503**，所以 `EMBEDDING_MAX_SEQ_LENGTH` 默认取 1024，
  留出一倍余量。取 512 不是不行，但调到 chunk 上限时会被悄悄截断。
- 模型 2.1GB，加载后常驻约 2.5GB RSS，16G 内存的机器跑得动。
- 没有 MPS/CUDA 时就是纯 CPU 8 线程，可接受；有 GPU 用 `EMBEDDING_DEVICE` 指定。

### 只改截断上限也会重嵌

`max_seq_length` 不改变维度，但它决定长块会不会被截断，所以同样进签名：

```
$ EMBEDDING_MAX_SEQ_LENGTH=512 .venv/bin/python -m app.ingest data/samples
  data/samples/hr-leave-policy.md                 3 chunks  updated  仅派生参数变化: ... max_seq=1024 ...

$ .venv/bin/python -m app.ingest data/samples      # 改回默认 1024
  data/samples/hr-leave-policy.md                 3 chunks  updated  仅派生参数变化: ... max_seq=512 ...
```

（detail 里打印的是库里原有的值，新值写回后再次执行就 `skipped` 了。）
这样就不会出现「一半 chunk 按 1024 截断、一半按 256 截断」却毫不知情的情况。

### 旧 schema 也会被拦住

后来给 `documents` 加了 `max_seq_length` 列，旧表直接就报：

```
错误: documents 表缺少列 ['max_seq_length']（旧版 schema）。请用 --reset 重建表。
```

不用人去比对 `\d documents`，启动时就告诉你缺什么。

## 检索与带引用生成

```bash
# 默认：检索 top-5，DeepSeek 生成带 [n] 引用的回答
.venv/bin/python -m app.ask "员工年假怎么计算"

# 只看检索，不调用生成模型
.venv/bin/python -m app.ask "住宿报销标准" --extractive --show-chunks

# 调整召回
.venv/bin/python -m app.ask "出差安全要求" --top-k 8 --min-score 0.3
```

### 一条 query 的完整输出

跨两个文档提问，可以看清引用是怎么落到具体文件的：

```
$ .venv/bin/python -m app.ask "出差住宿报销标准是多少？年假申请要提前几天？"
embedding: local:BAAI/bge-m3 (dim=1024)  top_k=5
检索命中 5 块:
  [1] expense-policy.md#0              score=0.7700  # 差旅与费用报销管理办法 本办法规定了员工因公出差与日常...
  [2] expense-policy.md#1              score=0.7272  120 元，其他城市每天 90 元，无需提供发票。出差补贴与餐补不重复享受...
  [3] hr-leave-policy.md#0             score=0.6271  # 员工休假与考勤制度 本制度适用于公司全体正式员工与试用期员工...
  [4] hr-leave-policy.md#1             score=0.5974  证明。病假期间工资按当地最低工资标准的 80% 发放...
  [5] hr-leave-policy.md#2             score=0.5305  作时长不少于 8 小时。忘记打卡每月可补卡三次...

========================================================================
问题: 出差住宿报销标准是多少？年假申请要提前几天？
------------------------------------------------------------------------
**出差住宿报销标准**：按城市分级，一线城市每晚不超过 600 元，新一线城市不超过 450 元，
其他城市不超过 350 元；超标部分由个人承担，因会议指定酒店导致超标的，需附会议通知
经部门负责人特批 [1]。

**年假申请时限**：需提前三个工作日提交；连续休假超过五天需直属主管与部门负责人
双重审批 [3]。
------------------------------------------------------------------------
  引用:
    [1] data/samples/expense-policy.md （第 0 块，score=0.7700）
    [3] data/samples/hr-leave-policy.md （第 0 块，score=0.6271）
  模型: deepseek-flash | tokens: prompt=1505 completion=91
========================================================================
```

两个引用分别落到报销制度和休假制度，不是同一份文件凑出来的。整条链路
（加载模型 + 检索 + 生成）10 秒左右。

### 库外问题会拒答

```
$ .venv/bin/python -m app.ask "公司股票期权的行权价格和归属期怎么规定？"
检索命中 5 块:（最高分只有 0.46，全部是无关文档）
  现有资料未覆盖：给定片段只涉及休假考勤、信息安全、差旅报销，
  未包含股票期权行权价格或归属期的任何规定。
  引用: （无）
  结果: 材料不足，已如实拒答（未编造）
```

### 引用是怎么被校验的

生成模型不总是可信，所以引用做了代码侧校验，而不是把模型输出原样透给用户：

- `[n]` 必须落在本次检索结果的编号范围内，越界编号会被剔除并单独警告；
- **如实拒答**（以「现有资料未覆盖」开头）与**编了却没引用**是两种状态：
  前者是护栏生效，退出码 0；后者标记 `unsupported`，退出码 1；
- 检索为空（或全部低于 `min_score`）时**不调用生成模型**，直接回「现有资料未覆盖该问题」，
  从源头上避免「没有依据也硬答」；
- 没有 `DEEPSEEK_API_KEY` 时退到抽取式回答，明确标注「未调用生成模型」，
  绝不伪装成模型总结。

### 组件分层

- `app/retrieve.py`：只做「query → 向量 → top-k」；`_ACL_CLAUSE` 是 W3 的权限过滤点，
  目前等价 `TRUE`（所有 chunk 对所有人可见）。
- `app/generate.py`：prompt 约束 + 引用解析 + 拒答判定，不关心向量怎么来。
- `app/ask.py`：把两者接起来的 CLI；`retrieve_and_answer()` 已经是同步的可复用入口
  （FastAPI 的普通 `def` 端点会把它放在线程池里跑，不要写成 async）。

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
- embedding 模型/维度/切分参数变了 → 自动重切重嵌；维度变化需 `--reset`

## 测试

```bash
# 单元测试（不需要数据库、不需要模型权重）
.venv/bin/python -m unittest discover -s tests -v

# 加上数据库集成测试（会在临时 schema 里建表并清理）
EKA_TEST_DATABASE_URL=postgresql://eka:eka@127.0.0.1:5432/eka \
  .venv/bin/python -m unittest discover -s tests -v

# 真实模型冒烟（需要已下载 bge-m3，默认跳过）
EKA_TEST_LOCAL_MODEL=1 .venv/bin/python -m unittest tests.test_local_embedder_live -v
```

## 已知限制

- 导入是单进程同步的，大目录会慢；bge-m3 在 CPU 上是分钟级
- **没有 ACL / 权限字段**：`retrieve.py` 里的 `_ACL_CLAUSE` 是 W3 guardrail 的落点，
  当前等价 `TRUE`，即所有命中的块都对所有调用方可见
- 没有增量监听，只能手动重跑
- PDF/DOCX 未支持
- 生成模型的引用标注依赖 prompt 约束 + 后置校验，不是形式化保证
- 单机 bge-m3 只适合万级 chunk；再往上要评估专用向量服务
