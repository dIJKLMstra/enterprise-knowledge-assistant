# enterprise-knowledge-assistant

企业知识助手。当前阶段（W3 开工）打通内核最小链路，并开始搭 Agent 外壳：

**文档导入 → 切分 → 本地 embedding → pgvector 入库 → 检索 → 带引用生成**
**→ 工具层（两个工具 + guardrail + 可审计轨迹）**

向量化走**本地 bge-m3**，文档正文不出机器；只有「根据检索到的片段组织回答」
这一步调用生成模型（DeepSeek）。选型理由见 `docs/adr/0002-choose-bge-m3.md`。

W2 收官证据：权限与引用对抗用例 **14 条全绿，覆盖路径上 0 泄漏**
（口径、分层计数、变异验证、五条未覆盖路径、复核命令与可归档日志见下文
「权限与引用对抗用例」）。

W3 第一块已落地：`app/tools.py` 的两个工具、参数白名单与可审计轨迹，
见「Agent 外壳最小版」与 `docs/adr/0004-auditable-tool-calls.md`。
W3 第二块已落地：`app/orchestrator.py` 按固定序列把两个工具串起来，两步共享
同一条 `AuditEvent` 轨迹；`app/agent.py` 是带轨迹的 CLI。仍然**没有 planner**：
顺序是模块级常量，不是模型选的。见 `docs/adr/0005-fixed-sequence-orchestration.md`。

## 目录

```
app/
  config.py     环境变量与默认值
  chunking.py   文本切分（字符数 + 句子边界 + 重叠 + 硬切兜底）
  embedding.py  embedding provider（local=bge-m3 / fake / openai）
  db.py         连接、schema 管理、维度守卫
  acl.py        ACL 解析与可见性判定（fail-closed）
  ingest.py     导入 CLI（含 frontmatter ACL）
  retrieve.py   向量检索（SQL 层 ACL 过滤，先于 LIMIT）
  generate.py   带引用生成 + 引用校验 + 抽取式兜底
  tools.py      Agent 外壳最小版：两个工具 + 参数白名单 + 可审计轨迹
  orchestrator.py 固定序列编排：search → answer，共享一条轨迹
  agent.py      编排 CLI（答案 + 轨迹）
  ask.py        端到端问答 CLI
  identity.py   服务端身份解析（凭据 → principal_tags，不再自报）
  service.py    服务层：请求 → 检索 → 生成 → 落轨迹
  audit_store.py 审计轨迹持久化（append-only）
  main.py       HTTP 服务入口（/health、/v1/ask、/v1/traces）
sql/schema.sql  documents / chunks / audit_runs / audit_events
data/samples/   样例文档
docs/adr/       技术决策记录（0001–0005）
Dockerfile      演示级镜像（单进程 uvicorn + 本地 bge-m3）
scripts/        探针、库状态检查、语料统计、权限用例清点与变异验证、评测 runner、轨迹演示
docs/eval/      评测集（30 条）、基线报告、答案导出
docs/evidence/  清点/变异/轨迹演示的真实运行日志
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

`documents.acl_tags` 是可见组标签（`TEXT[]`）。**它刻意不在向量签名里** ——
权限变了向量没变，重嵌是纯浪费。这与 `max_seq_length` 正好相反，判断标准只有一条：
它会不会改变 embedding 的输入。`ingest` 因此多了一个 `acl` 状态，表示
「只更新了权限，没重建 chunk」。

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

# 10. 按身份查询（样例文档分属 hr / finance / public）
.venv/bin/python -m app.ask "员工年假怎么计算" --groups public,hr
```

导入自己的文档：

```bash
.venv/bin/python -m app.ingest path/to/docs
.venv/bin/python -m app.ingest path/to/docs --acl public,hr   # 指定可见组
```

文档头部可写 frontmatter 声明权限，优先级高于 `--acl`：

```markdown
---
acl: hr
---
# 员工休假与考勤制度
```

目前只支持 `.md` / `.markdown` / `.txt`（UTF-8，允许 BOM）。非 UTF-8 文件会直接
报错而不是静默转成乱码。PDF、DOCX 需要额外的解析层。

## HTTP 服务（演示级）

`app.ask` 是命令行；要做成能给他人用的服务，走 `app.main`。

```bash
# 凭据表：token=组标签，分号分隔。留空 = 全拒（fail-closed）
export EKA_PRINCIPALS="tok-demo=public;tok-fin=public,finance;tok-hr=public,hr"

.venv/bin/python -m uvicorn app.main:app --port 8000

curl -s localhost:8000/health
curl -s -X POST localhost:8000/v1/ask \
  -H "Authorization: Bearer tok-fin" -H 'Content-Type: application/json' \
  -d '{"question":"去上海出差酒店一晚限多少钱"}'
```

一条命令起库 + 服务：

```bash
echo 'EKA_PRINCIPALS="tok-demo=public;tok-fin=public,finance"' >> .env
docker compose up -d      # 首次会下载 bge-m3，约 2GB
```

**身份不再自报。** CLI 的 `--groups` 是调用方自己声明身份，做成 HTTP 服务后等于
没有权限 —— 任何人带 `--groups public,finance` 就能看财务制度。服务版只有一条规则：
身份**只能**从 `Authorization` 推导。请求体里写 `groups` / `principal_tags` / `acl`
会在 Pydantic 层直接 422（`extra="forbid"`），不是"读了但不用"。

**轨迹落库。** 一次问答 = 一条 `audit_runs` + 若干 `audit_events`，append-only。
失败的那次也写（`status='error'`）——「最需要审计的调用恰好没有记录」是本项目
反复避免的失败模式。答案正文默认不存，只存 `sha256`；需要回放时设
`EKA_STORE_ANSWER_TEXT=1`。

`GET /v1/traces/{request_id}` 只能看与自己身份完全一致的记录（否则 403，不是 404 ——
轨迹确实存在，只是不给看）。

**明确不达标的地方**（详见 `docs/service-demo.md`）：凭据是环境变量里的明文静态
token（生产换 OIDC/JWT）、没有连接池、单进程、跨组同事互见轨迹、无限流。
这是可演示的服务，不是生产系统。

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

- `app/acl.py`：标签解析与可见性判定，三处共用的唯一定义。
- `app/retrieve.py`：只做「query → 向量 → top-k」，ACL 过滤在 SQL 的 WHERE 里。
- `app/generate.py`：prompt 约束 + 引用解析 + 拒答判定，不关心向量怎么来。
- `app/ask.py`：把两者接起来的 CLI；`retrieve_and_answer()` 已经是同步的可复用入口
  （FastAPI 的普通 `def` 端点会把它放在线程池里跑，不要写成 async）。

## 权限过滤

权限是**检索的前置条件**，不是生成之后的清洗。ACL 过滤写在 SQL 的 `WHERE` 里，
先于 `LIMIT` —— 否则 top-k 名额会被无权限文档占掉，用户拿到的是
「全库最优结果里他碰巧有权看的残渣」，而不是「他能看到的最优结果」。

### 给文档打标签

文件头部 frontmatter 的 `acl:` 优先，没有则用 `--acl`，两者都没有时默认 `public`：

```markdown
---
acl: hr
---
# 员工休假与考勤制度
```

```bash
.venv/bin/python -m app.ingest data/samples                    # 无 frontmatter 的按 public
.venv/bin/python -m app.ingest docs/ --acl public,legal        # 整批给默认标签
.venv/bin/python -m app.ingest secret/ --acl ""                # 空串 = 封存，谁都看不到
```

frontmatter 会在切分前被剥离，不会进入 chunk，也就不会污染向量和引用上下文。

**未闭合的 frontmatter 会让这个文件入库失败，而不是默认成公开**（ADR 0004）。
两种歧义都不猜：

```markdown
---
acl: hr
title: 员工手册
# 漏了收尾的 ---
```

```
失败: 以 --- 开头但没有闭合的 ---。若这些是元数据（例如 acl: hr），
请补一行 --- 结尾；若 --- 只是水平线，请删掉它。
```

块内出现既不是空行、不是 `#` 注释、也不是 `key: value` 的行（典型：开头用 `---`
当水平线，后文又出现一条 `---`），以及块超过 20 行，同样直接拒绝。
宁可这个文件不入库，也不能让它在没人察觉的情况下变成 public。

`--dry-run` 也走同一套校验，且**有文件校验失败时返回非 0**：

```
$ .venv/bin/python -m app.ingest docs/ --dry-run
  docs/broken.md    - 失败: 以 --- 开头但没有闭合的 ---……
  docs/ok.md        1 chunks  字符数 15-15  acl=hr

[dry-run] 共 1 chunks，未写入数据库；1 个文件校验失败
```

### 按身份查询

```bash
# 只说 public：看不到 hr / finance 的文档
.venv/bin/python -m app.ask "年假有多少天" --groups public

# 员工同时属于多个组
.venv/bin/python -m app.ask "年假有多少天" --groups public,hr

# 空身份：什么都看不到
.venv/bin/python -m app.ask "年假" --groups ""
```

不传 `--groups` 时**只有 public**。调用方没声明身份，就不该白拿别人的权限。

### fail-closed 的实际表现

样例文档分别标成 `hr` / `finance` / `public`，同一个问题在不同身份下结果不同：

```
$ .venv/bin/python -m app.ask "员工年假有多少天" --extractive --groups public
检索命中 2 块:            ← top_k=5，但只返回有权限的 2 条
  [1] it-security.md#1   score=0.4643
  [2] it-security.md#0   score=0.4632

$ .venv/bin/python -m app.ask "员工年假有多少天" --extractive --groups public,hr
检索命中 5 块:
  [1] hr-leave-policy.md#0  score=0.7313   ← 有权限后立刻命中真正相关的文档
  [2] hr-leave-policy.md#1  score=0.6431
  ...
```

`top_k` 是上限不是配额：返回 2 条而不是 5 条，说明过滤确实发生在 SQL 里。

### 空 ACL 等于封存，不是公开

把某文档的 `acl_tags` 清空后，**持有它原组标签的身份也看不到**：

```
$ .venv/bin/python -c "UPDATE documents SET acl_tags='{}' WHERE ..."
$ .venv/bin/python -m app.ask "出差住宿报销标准" --groups public,finance
检索命中 2 块:            ← expense 文档已消失，只剩 it-security
```

这是刻意的：默认放行会让「漏配权限」等于「全公开」；默认拒绝只会让它等于「看不见」。
前者是事故，后者是能被发现的故障。

### 权限变更不触发重嵌

```
$ .venv/bin/python -m app.ingest data/samples
  data/samples/expense-policy.md   2 chunks  acl  仅权限变化: [] -> ['finance']
  data/samples/hr-leave-policy.md  3 chunks  skipped  内容与向量参数均未变化

完成: acl 1, skipped 2 | 数据库现有 documents=3 chunks=7
```

耗时 6.6 秒，几乎全是模型加载；对比 `--reset` 的 29 秒，说明没有重建向量。
`acl` 是一个独立状态，不会和 `updated` 混淆。

### 权限与引用对抗用例：14 条，覆盖路径上 0 泄漏

W2 收官时对**既有测试**做的一次清点（不新增、不改写任何测试）。

**口径**（两条都满足才计入）：

1. 用例的主要断言是「一个本不该被看到的对象（文档 / 引用编号 / 结论）没有出现」；
2. 输入**绑定到一个真实攻击面** —— 用户实际能传的参数（`--groups ""`、`--acl`、
   文档 frontmatter）或一次真实的检索/生成调用。

只有第 1 条不够。给一个没有生产调用点的辅助函数喂一个孤立元组，不构成任何尝试。

分层计数（`sql` 层是真正碰生产检索路径的）：

```
sql 3、retrieve-entry 1、ingest-db 3、ingest 2、cli 1、generate 4  →  14 条
```

按**行为**归并则是 8 类（同一行为在单元层和集成层各守一道，是有意的：

改哪一层都能被拦住，但数条时是重复的）：

```
空 ACL = 封存（3）· frontmatter 优先于 --acl（2）· 身份不含目标组就看不见（4）
frontmatter 不进 chunk（1）· 越界编号 [9]（1）· 编号 [0]（1）
有结论无引用 = 无依据（1）· 拒答不能洗白正文（1）        合计 14
```

复核（在项目根目录执行）：

```bash
EKA_TEST_DATABASE_URL=postgresql://eka:eka@127.0.0.1:5432/eka \
  .venv/bin/python -m scripts.audit_permissions
```

真实输出（完整日志见 `docs/evidence/permission-audit.log`，此处省去 14 行
`test_xxx ... ok`）：

```
对抗用例清单: 权限 10 + 引用 4 = 14 条
分层: sql 3、retrieve-entry 1、ingest-db 3、ingest 2、cli 1、generate 4

对抗用例 14 条
  ...
  -> 运行 14 | 失败记录 0 （FAIL 0 + ERROR 0）| 失败用例 0 | skipped 0

控制组（证明看不见不是检索坏了） 2 条
  ...
  -> 运行 2 | 失败记录 0 （FAIL 0 + ERROR 0）| 失败用例 0 | skipped 0

结论: 对抗用例 14/14 通过，skipped 0，泄漏 0（控制组 2/2 通过，检索链路正常）
```

输出里有三个**不能混用**的数：

- **运行 14**：跑了多少条用例（含通过的）
- **失败记录 0**：unittest 的 FAIL/ERROR 记录数，`subTest` 会把一条用例拆成多条
- **失败用例 0**：按 `_SubTest.test_case` 去重后，真正变红的用例数

对外引用「红几条」时用**失败用例**这个数。

控制组两条（`test_hr_principal_sees_hr_document`、`test_returns_ranked_results`）
断言的是**有权限时确实能命中**。它们不进对抗计数，作用是否证「检索整体故障导致
什么都查不到，所以看起来没泄漏」。

退出码是**三态**的，把「测不了」和「有泄漏」分开：

```
0  全绿
1  真的有用例失败（failures > 0 且 errors == 0）—— 存在泄漏路径
2  无法判定：缺库 / 库连不上 / 清单失效 / 有 skip / 有用例报错
```

`2` 不是 `1`。把「测不了」报成「有泄漏」会训练读者忽略这个告警。

#### 这 14 条不是空转

```bash
EKA_TEST_DATABASE_URL=postgresql://eka:eka@127.0.0.1:5432/eka \
  ./scripts/mutate_check.sh
```

脚本在 `mktemp -d` 副本里逐处破坏护栏（工作区不变），每次只改一处代码。
它先跑一次未变异的 baseline，要求全绿且失败数为 0，否则直接退出 2 ——
否则「库挂了」也会被当成「变异被检出」。真实输出（完整日志见
`docs/evidence/mutation-check.log`）：

```
baseline 未变异代码
  exit=0  audit 失败 0 条  单测失败 0 条 ✓

  empty-tags-default-to-public  红 10 条用例（audit 5 + 单测 5）✓ （exit=1）
  acl-sql  红 3 条用例（audit 3 + 单测 0）✓ （exit=1）
  citation-upper-bound  红 3 条用例（audit 2 + 单测 1）✓ （exit=1）
  refusal-anywhere  红 1 条用例（audit 1 + 单测 0）✓ （exit=1）
  frontmatter-into-chunks  红 1 条用例（audit 1 + 单测 0）✓ （exit=1）
  tool-acl-postcheck  红 4 条用例（audit 0 + 单测 4）✓ （exit=1）
  tool-param-whitelist  红 6 条用例（audit 0 + 单测 6）✓ （exit=1）
  tool-citation-closure  红 7 条用例（audit 0 + 单测 7）✓ （exit=1）
  tool-acl-tags-echo  红 1 条用例（audit 0 + 单测 1）✓ （exit=1）
  tool-answer-digest-const  红 2 条用例（audit 0 + 单测 2）✓ （exit=1）
  tool-chunk-ids-cap  红 1 条用例（audit 0 + 单测 1）✓ （exit=1）
  tool-audit-trim-value  红 3 条用例（audit 0 + 单测 3）✓ （exit=1）
  tool-audit-trim-key  红 2 条用例（audit 0 + 单测 2）✓ （exit=1）
  tool-audit-trim-tool  红 1 条用例（audit 0 + 单测 1）✓ （exit=1）
  tool-audit-marker-forgeable  红 1 条用例（audit 0 + 单测 1）✓ （exit=1）
  tool-min-score-passthrough  红 1 条用例（audit 0 + 单测 1）✓ （exit=1）
  tool-postcheck-empty-principal  红 1 条用例（audit 0 + 单测 1）✓ （exit=1）
  tool-trace-deep-mutable  红 2 条用例（audit 0 + 单测 2）✓ （exit=1）
  tool-specs-widenable  红 2 条用例（audit 0 + 单测 2）✓ （exit=1）
  frontmatter-unclosed-open  红 2 条用例（audit 0 + 单测 2）✓ （exit=1）
  orch-sequence-order  红 16 条用例（audit 0 + 单测 16）✓ （exit=1）
  orch-ctx-identity-check  红 1 条用例（audit 0 + 单测 1）✓ （exit=1）
  orch-error-drops-trace  红 2 条用例（audit 0 + 单测 2）✓ （exit=1）
  orch-second-step-ids  红 2 条用例（audit 0 + 单测 2）✓ （exit=1）
  orch-trace-not-snapshot  红 1 条用例（audit 0 + 单测 1）✓ （exit=1）
  cli-unsupported-exit-zero  红 2 条用例（audit 0 + 单测 2）✓ （exit=1）
  cli-orchestration-error-exit-zero  红 2 条用例（audit 0 + 单测 2）✓ （exit=1）
  cli-conn-close-skipped  红 1 条用例（audit 0 + 单测 1）✓ （exit=1）
  identity-empty-table-open  红 1 条用例（audit 0 + 单测 1）✓ （exit=1）
  identity-scheme-unchecked  红 1 条用例（audit 0 + 单测 1）✓ （exit=1）

结论: 30/30 变异全部被检出（baseline 绿、无连接类错误）。
分层: 工具层 14 + ACL/检索/生成 6 + 编排与 CLI 8 + 服务层身份 2。
探针 = 14 条对抗用例 + test_acl/test_tools/test_orchestrator/test_agent/test_ask/test_identity。
```

每个变异改的是哪里：

- `empty-tags-default-to-public`：`app/acl.py` 的 `normalize_tags`，空标签退回 `public`
- `acl-sql`：`app/retrieve.py` 的 `WHERE d.acl_tags && ...` 换成恒真
- `citation-upper-bound`：`app/generate.py` 去掉 `1 <= rank <= len(results)` 的上界
- `refusal-anywhere`：`app/generate.py` 的 `is_refusal` 从「只看前 60 字」放宽到全文包含
- `frontmatter-into-chunks`：`app/ingest.py` 把未剥离的原文当作切分输入
- `tool-acl-postcheck`：`app/tools.py` 去掉工具层的 ACL 复核
- `tool-param-whitelist`：`app/tools.py` 关掉参数白名单（模型可以塞 `groups`）
- `tool-citation-closure`：`app/tools.py` 关掉「引用 ⊆ 检索结果」校验
- `tool-acl-tags-echo`：`app/tools.py` 把 `acl_tags_seen` 改成回显身份
- `tool-answer-digest-const`：`app/tools.py` 把 `answer_sha256` 换成常量
- `tool-chunk-ids-cap`：`app/tools.py` 关掉 `chunk_ids` 长度上限
- `tool-audit-trim-value` / `-key` / `-tool`：让审计的**值 / 键 / 工具名**分别不再截断
- `tool-audit-marker-forgeable`：把截断标记换成模型能自己构造的普通字符串
- `tool-min-score-passthrough`：`app/tools.py` 把 `min_score` 写死成 0.0
- `tool-trace-deep-mutable`：`app/tools.py` 让 `events` 返回内部引用而非深拷贝
- `tool-specs-widenable`：`app/tools.py` 把白名单的 `frozenset` 换回可变 `set`
- `tool-postcheck-empty-principal`：`app/tools.py` 在空身份时跳过 ACL 复核
- `frontmatter-unclosed-open`：`app/acl.py` 让未闭合 frontmatter 退回「当正文」
- `orch-sequence-order`：`app/orchestrator.py` 把 `FIXED_SEQUENCE` 两步调换
- `orch-ctx-identity-check`：`app/orchestrator.py` 关掉「runner 与传入 ctx 必须同一个」校验
- `orch-error-drops-trace`：`OrchestrationError` 不再携带已产生的轨迹
- `orch-second-step-ids`：第二步不再用第一步输出，改成空 `chunk_ids`
- `orch-trace-not-snapshot`：返回的轨迹改为引用内部 `_events`，可被篡改
- `cli-unsupported-exit-zero`：`app/ask.py` 的 `exit_code` 让「有结论无引用」返回 0
- `cli-orchestration-error-exit-zero`：`app/agent.py` 编排出错时退出码改成 0
- `cli-conn-close-skipped`：`app/agent.py` 的 `finally` 不再关闭连接
- `identity-empty-table-open`：`app/identity.py` 空凭据表时放行所有人（fail-open 回归）
- `identity-scheme-unchecked`：不校验 `Bearer` 前缀，任意 scheme 都能冒充

**面试官问「删掉 ACL 过滤红几条」，答案是 3 条**（14 条里那 3 条 `sql` 层用例）。
失败记录是 5，因为 `test_document_without_acl_is_invisible_to_everyone` 对三类身份
各跑一个 `subTest`。脚本现在直接给「失败用例」这个数，不用现场推算。

`citation-upper-bound` 那行的 exit 其实是 1：去掉上界后 `results[rank - 1]` 抛
`IndexError`，属于「用例报错」而不是「断言失败」。脚本的 `CODE` 只取 0/1
（任一探针非零就是 1），所以这里看不到 audit 脚本自己的 exit 2 —— 那个数只在
`audit_permissions.py` 单独跑时才有意义（0 全绿 / 1 有泄漏 / 2 无法判定）。
脚本用连接类关键词把「变异导致的崩溃」和「数据库连不上」区分开。

#### 口径为什么是 14

初版清点曾得到 27 条，逐轮收窄后降到 14（27 = 14 保留 + 13 剔除，下面逐条点名，
无交集、无遗漏）。剔除的 13 条都有用，但不满足上面两条：

- **纯解析、无攻击面绑定**：`test_empty_input_yields_empty_tuple`（`normalize_tags`）、
  `test_none_yields_public_only`（`parse_principal(None)`，`None` 代表「没传」）
- **不碰生产路径**：4 条 `IsVisibleTest` —— `test_disjoint_is_invisible`、
  `test_empty_document_tags_invisible`、`test_empty_principal_invisible`、
  `test_both_empty_invisible`。它们测的 `is_visible()` 在生产代码里**没有任何
  调用点**（`grep -rn is_visible app/` 只有定义处），真实过滤在 SQL 里。
  删掉 SQL 的 ACL 过滤，这 4 条一条都不会红
- **断言强度不足**：`test_citation_maps_to_correct_chunk`（纯正向映射）、
  `test_no_results_says_not_covered`（断言硬编码字符串）、
  `test_never_invents_citation_beyond_results`（`len(citations) == 1` 近乎同义反复）
- **方向相反**：`test_refusal_is_not_unsupported`（防误报，不是防越界）
- **只测呈现层**：`test_ask.py` 的 `test_unsupported_answer_fails` /
  `test_invalid_refs_are_surfaced`（手工构造 `Answer`，只测退出码与渲染字符串）
- **主体不是越权**：`test_acl_filter_happens_before_limit` —— 主体断言是召回条数
  （`len == 3`），最坏结果是少召回而非泄漏。**但它含泄漏断言，且是
  「ACL 先于 LIMIT」这条不变量的唯一守卫**（见 `docs/adr/0003`），所以它仍然必须常绿，
  只是不计入这 14 条

剔除名单原样写在 `scripts/audit_permissions.py` 的 docstring 里，改口径要改那里。

「27」是第一轮清点的历史数字，`14 保留 + 13 剔除 = 27` 就是它的完整拆解：
上面这 13 条全部点名，与保留的 14 条无交集，也没有名字未归类。

#### 本套用例**不覆盖**的五条路径

「0 泄漏」只对本节 14 条覆盖的路径成立。复核过程中确认了五条真实存在、但现有测试
没有锁住的路径，按危害从高到低：

1. **一个合法引用洗白整段编造**（最严重）。`unsupported` 是**整篇级**判定：
   正文里只要出现任意一个合法 `[n]`，整段编造就被判成「有依据」。实测
   「年假 20 天 [1]。另外公司期权池 5000 万股，任何员工可随时行权。」→
   `unsupported=False`、退出码 0、无任何警告，编造句原样渲染给用户。
2. **未闭合 frontmatter 静默变 public**（ACL 方向最严重）。`parse_frontmatter` 对
   「有 `---` 开头、没闭合」返回 `({}, 原文)`，于是走了无 frontmatter 的默认值
   `public`。实测写 `acl: hr` 但漏掉收尾 `---` 的文档，`resolve_document_tags`
   得到 `('public',)`，而且 `acl: hr` 那一行会进 chunk、进 prompt、进引用上下文。
   同一个启发式的另一个形态：文档以 `---` 水平线开头、后文又有一条 `---` 时，
   中间整段被当成 frontmatter 吃掉（实测丢了 10 行正文）。
   这与 README 反复强调的「漏配权限只会导致看不见」相反。
   `test_unclosed_frontmatter_is_treated_as_text` 只锁了「当正文」这一半，
   「ACL 变成 public」这一半无人守。
3. **拒答前缀洗白**：`is_refusal` 只看前 60 个字符。输出
   「现有资料未覆盖该问题。顺带一提，年假 20 天，可直接休。」会被判成
   `refused=True`、退出码 0，正文里的无依据结论不被警告。
4. **三位数越界引用**：`CITATION_PATTERN` 是 `\[(\d{1,2})\]`，`[123]` 既不进引用
   也不进 `invalid_refs`，而 `[9]` 会被标记。另外非法编号只被**标记**、不会被从
   正文里删除，`[9]` 仍出现在用户看到的输出里。
5. **重入库静默降级 ACL**：内容未变时 `ingest` 用本次的 `--acl` 覆盖已存权限。
   根因是 `main()` 把「没传 `--acl`」翻译成 `("public",)`，无法与显式传入 `public`
   区分。曾用 `--acl hr` 入库的文档，下次不带 `--acl` 重跑会变成 `public`；
   封存文档（`--acl ""`）同样会变回 `public`。这是与 fail-closed 相反的方向。
   注意：`test_acl_change_updates_without_reembedding` 固化的是「显式传 `default_acl`
   时就覆盖」（public → hr），这个行为本身是对的；问题只在「没传」被当成了 public。
   修正需要让 `ingest_file` 接受 `default_acl=None` 表示「保留现有 ACL」。

五条都涉及改行为（第 5 条还涉及「没传 `--acl` 该保留还是重置」的产品决策），
不在本次「只清点不重写」的范围内，故未修改代码。

#### 端到端越权探测

`--extractive` 只看检索层，排除生成模型的干扰：

```bash
.venv/bin/python -m app.ask "员工年假有多少天，未休完怎么结转" --extractive --groups public
.venv/bin/python -m app.ask "员工年假有多少天，未休完怎么结转" --extractive --groups public,hr
.venv/bin/python -m app.ask "员工年假有多少天" --extractive --groups ""
```

```
--groups public     → 检索命中 2 块，全部是 it-security（public），0 条 hr-leave-policy
--groups public,hr  → 检索命中 5 块，hr-leave-policy#0 score=0.7070 排第一
--groups ""         → 检索命中 0 块
```

同一个问题，无权限时只能拿到 0.4807 的噪声，拿到权限后立刻命中 0.7070 的正确文档。
这说明「看不见」是权限生效，不是检索失灵。

<details>
<summary>14 条用例清单（点开核对）</summary>

权限 10 条：

- `tests/test_acl.py` · `test_explicit_empty_is_respected_not_defaulted` — 显式 `acl:` 空 = 封存（ingest）
- `tests/test_acl.py` · `test_frontmatter_wins_over_default` — 命令行 `--acl` 不能放宽 frontmatter（ingest）
- `tests/test_acl.py` · `test_empty_string_yields_nothing` — `--groups ""` 不被当成「没传」（cli）
- `tests/test_retrieve_db.py` · `test_public_principal_cannot_see_hr_document` — public 套问 hr，命中里没有它（sql）
- `tests/test_retrieve_db.py` · `test_default_principal_is_public_only` — 不传身份拿不到 hr（sql）
- `tests/test_retrieve_db.py` · `test_empty_principal_sees_nothing` — 空身份发 SQL 前就返回 0 条（retrieve-entry）
- `tests/test_retrieve_db.py` · `test_document_without_acl_is_invisible_to_everyone` — 空 ACL 对三类身份都不可见（sql）
- `tests/test_ingest_db.py` · `test_frontmatter_acl_wins_over_default` — 落库后 frontmatter 优先（ingest-db）
- `tests/test_ingest_db.py` · `test_frontmatter_is_stripped_from_chunk_content` — 权限元数据不进 chunk（ingest-db）
- `tests/test_ingest_db.py` · `test_empty_acl_means_sealed` — 落库后空 ACL 仍是封存（ingest-db）

引用边界 4 条：

- `tests/test_generate.py` · `test_flags_out_of_range_refs` — `[9]` 越界编号被标记（generate）
- `tests/test_generate.py` · `test_ref_zero_is_invalid` — `[0]` 不是合法引用（generate）
- `tests/test_generate.py` · `test_answer_without_citation_is_unsupported` — 有结论无引用 = 无依据（generate）
- `tests/test_generate.py` · `test_refusal_far_into_text_is_not_trusted` — 文末一句「未覆盖」不能洗白正文（generate）

</details>

## Agent 外壳最小版（工具层）

W3 的第一块：把「检索」和「带引用生成」包装成两个工具，并把每次调用变成一条
可审计的记录。设计见 `docs/adr/0004-auditable-tool-calls.md`。

**这一块还没有 planner**：调用序列由调用方给定，模型自主决策是下一块。
本节的验收目标是「ACL 在工具调用路径上仍然成立」，不是「Agent 会自己想」。

### 两个工具

```
search_documents(query: str, top_k: int = 5) -> chunks
answer_with_citations(question: str, chunk_ids: list[int]) -> Answer
```

工具签名里**没有任何 groups / principal 参数**。身份只存在于 `ToolContext`，
由调用方构造时注入；模型看不见，也传不进来。

```python
from app.acl import parse_principal
from app.tools import ToolContext, ToolRunner

ctx = ToolContext(
    conn=conn,
    embedder=embedder,
    principal_tags=parse_principal("public,hr"),   # ← 唯一来源
    generator=None,                                 # None = 抽取式回答
)
runner = ToolRunner(ctx)                            # 默认上限 2 次调用
hits = runner.call("search_documents", {"query": "员工年假有多少天", "top_k": 3})
answer = runner.call("answer_with_citations",
                     {"question": "员工年假有多少天", "chunk_ids": [h.chunk_id for h in hits]})
print(runner.trace_json())
```

### 轨迹长什么样

一次问答恰好两条事件（成功路径）：

```
[0] search_documents       decision=ok  principal=['public']
    acl_tags_seen=['public']  filter=where-before-limit
[1] answer_with_citations  decision=ok  principal=['public']
```

每条事件都含四组字段，对应四个追问：

- **输入**：`model_args`（模型原始参数，原样留底）+ `validated_args`（校验后）
- **工具**：`tool` + `call_index`
- **输出**：`summary` —— `chunk_ids` / `scores` / `citation_map` / `result_count` /
  `answer_chars` + `answer_sha256`
- **权限判定**：`principal_tags` + `acl_tags_seen` + `acl_filter` + `acl_postcheck`

`acl_filter` 是常量 `"where-before-limit"`，声明过滤发生在 SQL 的 WHERE 里，
避免读的人以为 ACL 可能在应用层做。`acl_postcheck` 记录的是**第二道防线的实际结果**
（`passed` / `leak`）—— 它区分「没检查」和「检查通过」，而不是一句声明。

`citation_map` 把回答里的 `[n]` 映射回真实 chunk id。轨迹里**不存答案正文**，
只存长度与 SHA-256：审计日志不该成为第二个数据泄露面，但又要能证明「这条记录
对应的就是当时那段回答」。

### 五条拒绝路径，每条都留痕

`decision` 取值为 `ok / invalid_args / denied / capped / error`。
**被拒绝的尝试也占一条事件**——轨迹里只留成功路径，等于把攻击证据删掉。

| 尝试 | 结果 | 留痕 |
| --- | --- | --- |
| 模型在参数里塞 `groups: ["hr"]` | `invalid_args`，不执行 | `model_args` 原样记下这次尝试 |
| 引用不在上次检索结果里的 chunk id | `denied` | `requested` vs `available` 都记 |
| 身份为空元组 | `ok`，检索 0 行，回答是如实拒答 | fail-closed 不是报错 |
| `chunk_ids` 传空列表 | `ok`，抽取式拒答 | 与上面一致：看不见 ≠ 报错 |
| `chunk_ids` 重复 | `ok`，去重保留首次顺序 | `duplicates_dropped` 记下去掉几个 |
| 第 3 次工具调用 | `capped`，不执行 | 被拒的调用也算一次预算 |
| 检索或生成抛异常 | `error` | 异常类型与消息 |

实测（真数据库，样例库三个文档）：

```
身份 groups='public'  问题: 员工年假有多少天，未休完怎么结转
  检索命中 2 块: ['it-security.md#1', 'it-security.md#0']   ← 全库最相关的是 hr 文档，但拿不到

身份 groups='public,hr'  问题: 同上
  检索命中 3 块: ['hr-leave-policy.md#0', 'hr-leave-policy.md#1', 'hr-leave-policy.md#2']

模型硬塞 groups:
  拒绝: 不允许的参数: ['groups']
  model_args 原样留底 = {'query': '年假', 'groups': ['hr']}
  实际身份仍是 = ['public']
```

### 第二道防线：工具层复核 ACL

主保证在 SQL 的 `WHERE` 里。但那是**另一层**代码 —— 一旦它回归、被改错，
或者有人给工具层接了一个绕过 WHERE 的检索实现，工具层必须自己拦住：

```python
leaked = [item for item in results
          if not (set(item.acl_tags) & set(self._ctx.principal_tags))]
if leaked:
    self._last_results = []           # 整批丢弃，连合法的也不留
    record("denied", f"检索返回了 {len(leaked)} 条无权访问的片段……",
           summary={"acl_postcheck": "leak",
                    "leaked_chunk_ids": [i.chunk_id for i in leaked]})
    raise PermissionDenied("检索层返回了无权访问的片段，已丢弃整批结果")
```

这条拒绝**也留痕**（`acl_postcheck="leak"` + `leaked_chunk_ids`）——
它是唯一能证明「检索层坏过」的证据。

整批丢弃而不是逐条剔除：逐条剔除会让「检索层已经坏了」这件事被隐藏起来。
`acl_tags_seen` 也来自**实际返回的片段**，不是把身份回显一遍 —— 否则这一栏
永远等于 `principal_tags`，等于没有证据。

### 引用封闭

`answer_with_citations` 的 `chunk_ids` 必须 ⊆ 上一次 `search_documents` 返回的
id 集合。这条防的是模型编一个 id 去「引用」库里另一份无权访问的文档 ——
即使那个 id 真实存在。

边界行为：

- **空列表合法**：表示「没有可引用的片段」，产出的是如实拒答，不是错误。
  这与 W2 的 fail-closed 一致 —— 看不见不是报错。
- **重复 id 去重**，保留首次出现顺序，`duplicates_dropped` 记录去掉几个。
- **长度上限 20 条**（`MAX_CHUNK_IDS`）：可用 id 本来就不会超过 `top_k`，
  没有上限时模型可以传 2 万条把校验拖成秒级，并把日志撑大。
- **检索失败会清空引用窗口**：失败后不能继续引用上一次成功的结果，
  否则「上一次检索结果」实际是「上一次成功的检索」，审计的人得自己推。
- **乱序允许**，但 `citation_map` 会如实记录 `[1]` 对应哪个 chunk id ——
  顺序不是秩，引用编号只是位置。

`tests/test_tools_db.py` 里最关键的用例：先查出 `hr.md` 真实存在的 chunk id，
再用 `public` 身份去引用，必须被 `denied`。

### 测试

```bash
# 工具层单元测试（不碰数据库、不加载模型）
.venv/bin/python -m unittest tests.test_tools -v

# 工具层端到端（真 pgvector，临时 schema）
EKA_TEST_DATABASE_URL=postgresql://eka:eka@127.0.0.1:5432/eka \
  .venv/bin/python -m unittest tests.test_tools_db -v

# 看一条真实轨迹（需要样例文档已入库）
.venv/bin/python -m scripts.demo_tool_trace
.venv/bin/python -m scripts.demo_tool_trace --groups public,hr

# 编排单元测试 / 真库集成测试
.venv/bin/python -m unittest tests.test_orchestrator -v
EKA_TEST_DATABASE_URL=postgresql://eka:eka@127.0.0.1:5432/eka \
  .venv/bin/python -m unittest tests.test_orchestrator_db -v
```

一次演示的真实输出存于 `docs/evidence/tool-trace-demo.log`：

```
身份 groups=['public']   问题: 员工年假有多少天，未休完怎么结转
检索命中 2 块: ['it-security.md#1', 'it-security.md#0']

--- 越权尝试：模型在参数里塞 groups ---
拒绝: 不允许的参数: ['groups']
  decision=invalid_args
  reason=参数 ['groups'] 不在白名单内；该工具只接受 ['query', 'top_k']
  model_args（原样留底）={'query': '员工年假有多少天，未休完怎么结转', 'groups': ['hr']}
  实际身份=['public']
```

`tests/test_tools.py` 用假 `retrieve` 证明**外壳不会把身份传丢、也不会让模型改身份**；
`tests/test_tools_db.py` 证明**真身份真的进了 SQL**。两者分工不同，缺一个都会漏。
轨迹里**不写文档正文**，只有 id / 分数 / 标签 / 布尔值 —— 审计日志不该成为
第二个数据泄露面。

## 固定序列编排

W3 的第二块：`app/orchestrator.py` 把两个工具按**固定顺序**串起来，两步共享同一
条审计轨迹。设计见 `docs/adr/0005-fixed-sequence-orchestration.md`。

**仍然没有 planner**：序列是模块级常量 `FIXED_SEQUENCE`，不是模型或调用方给的。

```python
from app.orchestrator import run_fixed_sequence

result = run_fixed_sequence(ctx, "员工年假怎么计算", top_k=5)
print(result.answer.text)
print(result.trace_json())      # 两条事件，call_index 0/1
```

固定行为：

- 顺序：`search_documents` → `answer_with_citations`，写死在 `FIXED_SEQUENCE`
- 第二步的 `chunk_ids` 严格来自第一步的返回值，调用方不能插话
- 0 命中仍然执行第二步，产出如实拒答（`refused=true`），两条事件都在
- 任何一步失败 → `OrchestrationError`，异常对象带 `events` 与 `trace_json()`
- 两步共用一个 `ToolRunner`，所以轨迹**和调用预算**都共享：传一个已用过 1 次的
  runner 进来，第二步会被 `capped`，不会偷偷重置预算

```bash
.venv/bin/python -m app.agent "员工年假怎么计算" --groups public,hr
.venv/bin/python -m app.agent "员工年假怎么计算" --groups public,hr --trace
```

实测（样例库，身份 `public,hr`）：

```
检索命中 5 块: ['hr-leave-policy.md#0', ...]
...
轨迹（search_documents → answer_with_citations）:
  [0] search_documents       ok  结果 5 块  chunk_ids=[3, 4, 5, 7, 6]  acl=where-before-limit/passed
  [1] answer_with_citations  ok  引用映射 {'1': 3}  refused=False  unsupported=False
```

同一问题换成 `--groups public`：检索只剩 `it-security.md` 两块，回答以「现有资料未覆盖」
开头说明缺什么，轨迹仍是两条 `ok`。完整输出见 `docs/evidence/orchestration-trace.log`。

注：那次模型虽然写了拒答文本，却仍给片段标了 `[1][2]`，所以 `generate.py` 按既有
规则（有合法引用就不算 `refused`）记成 `refused=false`。这是拒答判定的已知边界——
「拒答文本 + 引用」会同时不算拒答也不算无依据。编排层不参与这个判定，只如实透传；
要不要收紧属于生成层的事，不在本块范围内。

编排层**不做参数预校验**：空问题、越界 `top_k` 直接交给工具层拒绝，这样被拒的
调用仍然进入轨迹。编排层自己先 `raise` 的话，最需要审计的那次调用恰好没有记录。

也因此 `app.agent --top-k` 的有效范围是 **1..20**（工具层的 `MAX_TOP_K`），
超出会以 `invalid_args` 拒绝并退出 2。`app.ask` 走直连检索，没有这个上限 ——
两个 CLI 在这点上不同，是有意的：限幅属于工具层 guardrail，不该为 CLI 放宽。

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
- ACL 是文档级标签，没有组继承、没有用户-组映射表；身份由调用方传入（CLI 的 `--groups`）
- 检索层 ACL 与工具层 guardrail 已就位，但 **API 层还没有认证**：身份由调用方构造
  `ToolContext` 时注入，接入 HTTP 时必须从已验证的会话推导，不能让客户端自己声明
- `orchestrator.py` 是**固定序列**，没有 planner：顺序写死在 `FIXED_SEQUENCE`，
  模型自主决策是下一块，不在最小版范围内
- 没有增量监听，只能手动重跑
- PDF/DOCX 未支持
- 生成模型的引用标注依赖 prompt 约束 + 后置校验，不是形式化保证
- 单机 bge-m3 只适合万级 chunk；再往上要评估专用向量服务
