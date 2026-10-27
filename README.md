# enterprise-knowledge-assistant

企业知识助手。当前阶段（W2）打通内核最小链路：

**文档导入 → 切分 → 本地 embedding → pgvector 入库 → 检索 → 带引用生成**

向量化走**本地 bge-m3**，文档正文不出机器；只有「根据检索到的片段组织回答」
这一步调用生成模型（DeepSeek）。选型理由见 `docs/adr/0002-choose-bge-m3.md`。

W2 收官证据：权限与引用对抗用例 **14 条全绿，覆盖路径上 0 泄漏**
（口径、分层计数、变异验证、五条未覆盖路径、复核命令与可归档日志见下文
「权限与引用对抗用例」）。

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
  ask.py        端到端问答 CLI
sql/schema.sql  documents / chunks（含向量与切分参数）
data/samples/   样例文档
docs/adr/       技术决策记录
scripts/        探针、库状态检查、权限用例清点与变异验证
docs/evidence/  上面两个脚本的真实运行日志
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
  exit=0 失败用例=0 失败记录=0 ✓

  empty-tags-default-to-public  红 5 条用例（失败记录 6）✓ （exit=1）
  acl-sql                       红 3 条用例（失败记录 5）✓ （exit=1）
  citation-upper-bound          红 2 条用例（失败记录 2）✓ （exit=2）
  refusal-anywhere              红 1 条用例（失败记录 1）✓ （exit=1）
  frontmatter-into-chunks       红 1 条用例（失败记录 1）✓ （exit=1）

结论: 5/5 变异全部被检出（baseline 绿、无连接类错误）
```

每个变异改的是哪里：

- `empty-tags-default-to-public`：`app/acl.py` 的 `normalize_tags`，空标签退回 `public`
- `acl-sql`：`app/retrieve.py` 的 `WHERE d.acl_tags && ...` 换成恒真
- `citation-upper-bound`：`app/generate.py` 去掉 `1 <= rank <= len(results)` 的上界
- `refusal-anywhere`：`app/generate.py` 的 `is_refusal` 从「只看前 60 字」放宽到全文包含
- `frontmatter-into-chunks`：`app/ingest.py` 把未剥离的原文当作切分输入

**面试官问「删掉 ACL 过滤红几条」，答案是 3 条**（14 条里那 3 条 `sql` 层用例）。
失败记录是 5，因为 `test_document_without_acl_is_invisible_to_everyone` 对三类身份
各跑一个 `subTest`。脚本现在直接给「失败用例」这个数，不用现场推算。

第 3 行的 exit 是 2 而不是 1：去掉上界后 `results[rank - 1]` 抛 `IndexError`，
属于「报错」而不是「断言失败」，脚本用连接类关键词把这种崩溃和环境问题区分开。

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
- 检索层 ACL 已就位，但 **API 层还没有认证**：`/ask` 尚未接入，接入时必须从
  已验证的身份推导 `--groups`，不能让客户端自己声明
- 没有增量监听，只能手动重跑
- PDF/DOCX 未支持
- 生成模型的引用标注依赖 prompt 约束 + 后置校验，不是形式化保证
- 单机 bge-m3 只适合万级 chunk；再往上要评估专用向量服务
