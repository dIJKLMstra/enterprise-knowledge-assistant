# enterprise-knowledge-assistant

企业知识助手：文档导入、带权限过滤的向量检索、带引用回答，以及可恢复的差旅报销任务。
默认使用本地 bge-m3 生成向量、PostgreSQL + pgvector 存储；配置 DeepSeek 后启用生成回答。
未配置生成模型时，普通问答返回原文摘录。

CLI 已统一到 `app.agent`，支持两种模式；HTTP 使用同一个问答接口：

| 入口 | 行为 |
| --- | --- |
| `python -m app.agent` | 固定执行检索、回答两个工具，输出审计轨迹 |
| `python -m app.agent --loop` | 模型根据已有证据选择继续检索或回答，有步骤、时间和 token 上限 |
| `app.main:app` | Bearer 认证的 HTTP 问答、持久化轨迹、异步报销任务 |

HTTP 的 `mode` 默认为 `fixed`，传 `loop` 启用自主检索。报销任务生成草稿，用户确认后模拟提交。

## 快速开始

需要 Python 3.11、Docker，以及首次下载本地模型所需的网络和磁盘空间。
在仓库根目录运行：

```bash
python3.11 -m venv .venv
.venv/bin/pip install -r requirements-local.txt
cp .env.example .env

# 仅启动数据库；完整服务部署见下节
docker compose up -d db

# 不写数据库，先检查切分
.venv/bin/python -m app.ingest data/samples --dry-run

# 首次加载本地模型；重复导入会跳过内容与向量参数均未变化的文档
.venv/bin/python -m app.ingest data/samples
.venv/bin/python -m scripts.check_db

.venv/bin/python -m app.agent "员工年假怎么计算" --groups public,hr --show-chunks
.venv/bin/python -m app.agent "员工年假怎么计算" --groups public,hr --trace
```

将 `DEEPSEEK_API_KEY` 填入 `.env` 可启用生成回答。`--extractive` 只摘录原文，不调用生成模型。
`--show-chunks` 打印完整命中片段；生成调用失败默认退出并保留轨迹，
固定模式可加 `--fallback-extractive` 显式启用原文摘录兜底，失败原因写入工具事件。
CLI 的 `--groups` 是本地调用者自报标签，不是服务认证接口；省略时只有 `public`。

只跑单元测试或 fake/openai embedding 时，安装 `requirements.txt` 即可。
本地模型需要 `requirements-local.txt`；已有缓存会优先使用，`HF_HUB_OFFLINE=1` 可强制离线。
模型首次下载可按环境配置 `HF_ENDPOINT`。

## HTTP 服务

在 `.env` 配置服务身份，例如：

```dotenv
EKA_PRINCIPALS="tok-demo=public;tok-fin=public,finance;tok-hr=public,hr"
```

```bash
# 构建并启动数据库与 API；入口脚本会幂等导入 data/samples
docker compose up -d --build
docker compose logs -f api

curl -s localhost:8000/health
curl -s -X POST localhost:8000/v1/ask \
  -H 'Authorization: Bearer tok-fin' -H 'Content-Type: application/json' \
  -d '{"question":"去上海出差酒店一晚限多少钱"}'

# 也可连接本地数据库，直接运行 Python 服务
.venv/bin/python -m uvicorn app.main:app --port 8000
```

服务启动后，在浏览器打开 [制度问答页](http://localhost:8000/)。输入已配置的 Bearer token，
选择单次或多轮检索并发送问题。点击答案中的编号或下方的引用，可逐段查看引用片段及其出处。跨页 PDF 可在弹窗切换引用覆盖的原页。
每次打开都会校验当前文档权限及片段内容，引用失效时页面会提示。页面使用从 1 开始的片段序号，API 的 `chunk_index` 从 0 开始。

调试者提问时，网页会逐步显示检索词、命中片段的文件名和位置、工具耗时、引用数量及停止原因。
本机演示可使用以下配置，重启 API 后在问答页输入 `trace-demo`。两个凭据都只能查公共文档。

```dotenv
EKA_PRINCIPALS="demo-token=public;trace-demo=public"
EKA_DEBUG_TOKENS="trace-demo"
```

| 接口 | 用途 |
| --- | --- |
| `GET /health` | 存活与数据库连通性 |
| `GET /v1/sources/{source_key}/{chunk_index}?version=…` | 使用回答中返回的 `citations[].source_url` 和 Bearer 凭据读取对应原文 |
| `POST /v1/ask` | 问答；`question`、可选 `top_k`（1–20）和 `mode`（fixed / loop） |
| `GET /v1/traces/{request_id}` | 调试者读取自己发起的问答轨迹 |
| `POST /v1/tasks` | 创建差旅报销任务 |
| `GET /v1/tasks/{task_id}` | 读取状态、草稿和证据 |
| `POST /v1/tasks/{task_id}/input` | 按当前 revision 补充行程 |
| `POST /v1/tasks/{task_id}/confirm` | 确认当前草稿并安排模拟提交 |

交互式 API 文档位于 `/docs`，使用 Authorize 输入 Bearer token。
除健康检查外，以上业务接口都要求服务端凭据；请求体不能声明 `groups`、`principal_tags` 或 `acl`。
轨迹和任务按完整凭据指纹隔离，同组不同凭据也不能互读。
旧审计记录若没有可信凭据归属，HTTP 读取会拒绝，不回退到组匹配。

直接运行服务时，空 `EKA_PRINCIPALS` 拒绝所有业务请求。
Compose 为演示提供 `demo-token=public` 默认值，需访问 hr/finance 时应自行配置。

首次启动 API 会下载本地向量模型。已有模型缓存时可设置 `HF_CACHE_DIR` 指向宿主机缓存目录。已单独导入语料时，可在 API 容器的环境中设置 `EKA_SKIP_INGEST=1` 跳过启动导入。

报销字段、人工确认与状态流转详见 [服务说明](docs/service-demo.md)。

## 自主检索

```bash
# 模型根据每轮证据决定下一次检索，需生成模型和已入库语料
.venv/bin/python -m app.agent "员工离职前后需要完成哪些交接" --groups public,hr --loop

# 离线演示：固定模型回复和两份内置资料，执行真实循环与工具层
.venv/bin/python -m scripts.demo_knowledge_loop
```

HTTP 使用同一认证与轨迹查询：

```bash
curl -s -X POST localhost:8000/v1/ask \
  -H 'Authorization: Bearer tok-hr' -H 'Content-Type: application/json' \
  -d '{"question":"员工离职前后需要完成哪些交接","mode":"loop","top_k":5}'
```

默认响应为一次性 JSON，`tokens` 包含规划和回答的总用量。失败响应携带 `request_id`、
`stop_reason` 和 `X-Request-Id`，调试者可查询自己的已落库轨迹。HTTP 客户端不能覆盖服务端预算。

默认最多 8 次工具调用、90 秒、24,000 token；重复调用、未知引用和超预算会终止。
循环的引用只允许来自本次任务已检索且通过 ACL 校验的证据。
离线演示中的两份项目记录按关键词检索。给 `scripts.demo_knowledge_loop` 加 `--live`，即可在同一份资料上观察真实模型如何选择下一步。

## 导入与数据生命周期

支持文字型 PDF、Word `.docx` 和 UTF-8 的 `.md`、`.markdown`、`.txt`（容忍 BOM）。

所有格式按同一套字符窗口切分，默认每块最多 500 个字符，相邻块重叠约 80 字，优先在句末或换行处收尾。窗口可以跨 Markdown 段落、Word 表格行、PDF 页。每块保存其中各段在窗口中的起止偏移和来源位置，因此相同句子重复出现时仍能分别定位。

Markdown 引用标明正文段号和最近的 ATX 标题。Word 标明段号或表格行。PDF 保留从 1 开始的物理页码，空白页占页号。原页预览来自入库时保存的 PDF，纯扫描件需要先做 OCR。

打开引用或切换 PDF 页时，接口根据本次 Bearer 凭据取得身份标签，按路径摘要、片段序号和数据库中文档的当前 ACL 过滤，再校验 SHA-256 版本摘要。新版摘要包括片段文字、位置范围、各来源偏移和 PDF 文件版本。未认证返回 401，无权、片段失效或所选页不在引用内均返回 404。旧索引在重新导入前继续使用原版本校验。升级后按原权限和模型配置重新运行导入即可启用 v3 窗口。

例如，用 `.venv/bin/python -m app.ingest "data/差旅制度.pdf" --acl finance` 导入文字型 PDF。

例如，用 `.venv/bin/python -m app.ingest "data/差旅报销制度.docx" --acl finance` 导入一份财务制度。
用有财务权限的身份提问，点击引用即可看到文件名、位置（如「表 1 第 3 行」）和入库时的原文。
Word 导入范围为正文段落和表格文字。段落和表格行分别从 1 编号，空段落也占段号。图片、页眉和页脚不参与检索。

文档可以通过 frontmatter 指定 ACL：

```markdown
---
acl: hr
---
# 员工休假与考勤制度
```

```bash
.venv/bin/python -m app.ingest path/to/docs --acl public,hr
.venv/bin/python -m scripts.corpus_stats
```

文档 frontmatter 优先于 `--acl`；均未指定时默认 `public`。
显式空 ACL 表示无人可见；未闭合或歧义 frontmatter 会报错。

| 变化或选项 | 行为 |
| --- | --- |
| 内容、模型、切分参数、截断上限或 chunker 版本变化 | 自动重切、重嵌 |
| 仅 ACL 变化 | 更新权限，保留向量 |
| 文件变空 | 删除对应文档及 chunks |
| 文件从目录删除 | 导入该目录时加 `--prune` 才会清理库中旧记录 |
| `--force` | 即使签名未变也重新生成向量 |
| `--reset` | 删除并重建 documents/chunks；维度变化时使用，会清除现有语料 |
| `--no-index` | 不创建向量索引，不删除已有索引 |
| `--dry-run` | 只切分统计，不写库 |

向量维度与 schema 不一致时会报错。更换同维模型无需重建表，但需要重新导入语料。
`source_path` 相对项目根目录计算，避免因扫描起点不同而重复入库。

[样例语料](data/samples/)中的 20 篇制度由 Codewhale 合成，供容器启动和问答评测使用。报销计算绑定其中 `expense-policy.md` 的已审核版本。

## 跨格式住宿验收

样例在 `data/acceptance/travel/`。PDF 第 2 页给出虚构城市岚津市的档级，Word 表 1 第 3 行给出竹档的每人每晚限额。Word 中显式标记为重复表头的行会随各数据行入库，金额和单位可一起核对。

常规问答和验收共用一个 8000 端口。用现有数据库、本地 embedding 和已配置的 DeepSeek 启动服务：

```bash
.venv/bin/python -m app.ingest data/acceptance/travel
EKA_PRINCIPALS='demo-token=public;trace-demo=public;travel-demo=travel-directory,travel-rates;directory-demo=travel-directory;rates-demo=travel-rates;mixed-demo=public,travel-directory,travel-rates,travel-procedure' \
EKA_DEBUG_TOKENS='trace-demo;travel-demo;mixed-demo' .venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

在 [验收页](http://127.0.0.1:8000/) 输入 `travel-demo`，选择多轮检索，问「按试点制度，去岚津市出差，每人每晚住宿上限是多少元？」。预期为竹档、480 元，回答应引用 PDF 的城市条款和 Word 的金额行。

混合演示使用 `mixed-demo`。问「按试点制度，去岚津市出差属于哪个档级，每人每晚住宿上限多少元，返程后几个工作日内要提交住宿报销申请？请分别引用城市名录、限额表和报销指引。」预期依次为竹档、480 元和 5 个工作日，最后一项出自 Markdown 指引。

[跨格式评测说明](docs/eval/travel-formats.md)列出了 11 道浏览器题及判定标准。每道作答题检查答案和引用中的具体原文，每个新出现的原文链接用四种演示身份重放。两道多轮题限定每轮只取一个片段；三格式混合题使用页面默认召回数。

运行回归需要上述四种验收身份、Node.js、Chrome 和 Playwright。默认跑全套，也可只跑快速组或指定题号。

```bash
npm install --prefix /tmp/eka-browser-eval playwright
NODE_PATH=/tmp/eka-browser-eval/node_modules node scripts/check_travel_formats.cjs
NODE_PATH=/tmp/eka-browser-eval/node_modules node scripts/check_travel_formats.cjs smoke
NODE_PATH=/tmp/eka-browser-eval/node_modules node scripts/check_travel_formats.cjs ACL-RATE,ACL-CITY
```

## 配置

完整示例见 [.env.example](.env.example)，环境变量优先于项目根目录的 `.env`。

| 配置 | 默认值或用途 |
| --- | --- |
| `DATABASE_URL` | 本地 PostgreSQL；Compose 内使用 `db` 服务 |
| `EMBEDDING_PROVIDER` | `local`；也支持无语义能力的 `fake` 和远程 `openai` |
| `EMBEDDING_MODEL` | local 默认 `BAAI/bge-m3`，可指定本地模型目录 |
| `EMBEDDING_DIM` | local 留空，由模型读取维度；openai 需显式配置 |
| `EMBEDDING_BATCH_SIZE` / `EMBEDDING_MAX_SEQ_LENGTH` | 32 / 1024 |
| `EMBEDDING_DEVICE` | 可指定 cpu、mps、cuda |
| `CHUNK_SIZE` / `CHUNK_OVERLAP` | 500 / 80 字符 |
| `RETRIEVE_TOP_K` | CLI 默认 5；HTTP 默认 5，可由请求覆盖 |
| `RETRIEVE_MIN_SCORE` | 本地 HTTP 服务的相似度下限；CLI 使用 `--min-score` |
| `DEEPSEEK_API_KEY` / `DEEPSEEK_BASE_URL` / `DEEPSEEK_MODEL` | 生成模型配置 |
| `OPENAI_API_KEY` / `OPENAI_BASE_URL` | 远程 embedding 配置 |
| `EKA_PRINCIPALS` | 服务端 token 与标签映射 |
| `EKA_DEBUG_TOKENS` | 拥有调试权限的凭据，默认关闭，与文档组标签独立 |
| `EKA_STORE_ANSWER_TEXT` | 默认 0，问答审计只存答案 hash；设 1 保存正文 |

Compose 只转发 `docker-compose.yml` 中显式列出的变量。需要额外配置时使用 Compose override。

## 测试与评测

[知识问答 MVP 评测](docs/eval/README.md)分三组：20 道同题比较单次与多轮，8 个离线场景检查 Agent 执行过程，浏览器日常跑 3 题、发布前跑 11 题。

```bash
.venv/bin/python -m scripts.check_agent_scenarios
.venv/bin/python -m scripts.compare_retrieval --check-index
.venv/bin/python -m scripts.compare_retrieval --output /tmp/eka-paired.json
```

```bash
# 单元测试；API 测试需要 httpx
.venv/bin/pip install -r requirements.txt httpx
.venv/bin/python -m unittest discover -s tests -v

# 无数据库、无模型的语料与评测题面检查
.venv/bin/python -m scripts.corpus_stats
.venv/bin/python -m scripts.check_eval_cases

# 先准备独立的 pgvector 测试库，替换下例中的连接地址
EKA_TEST_DATABASE_URL=postgresql://eka:eka@127.0.0.1:5432/eka_test \
  .venv/bin/python -m unittest discover -s tests -v

# 真实本地模型冒烟，需要已缓存模型
EKA_TEST_LOCAL_MODEL=1 .venv/bin/python -m unittest tests.test_local_embedder_live -v

# 历史 W5 评测，需要已入库语料、本地模型与生成模型配置
.venv/bin/python -m scripts.run_eval --subset frozen
.venv/bin/python -m scripts.run_eval --write
```

未设置测试库或真实模型开关时，对应测试会标为 `skipped`。
[评测集说明](docs/eval/w5-eval-30.md)包含 30 条题目的口径和冻结子集。
带日期的基线与人工复核记录用于比较，不代表当前版本的最新运行结果。

| 脚本 | 用途 |
| --- | --- |
| `scripts.check_db` | 查看当前库的文档、向量签名及块数 |
| `scripts.corpus_stats` | 离线语料规模和 ACL 分布 |
| `scripts.check_eval_cases` | 评测题面、ACL、7 条机制题检查 |
| `scripts.run_eval` | 真实评测、结果回填与答案导出 |
| `scripts.audit_permissions` | 权限与引用对抗用例清点，缺测试数据库会失败 |
| `scripts/check_service_identity.sh` | 服务身份永久回归，CI 使用同一入口 |
| `scripts/mutate_check.sh` | 临时副本中的护栏变异验证，需测试数据库 |
| `scripts.demo_knowledge_loop` | 自主检索离线演示；`--live` 调用真实模型 |

## 代码结构

- `app/ingest.py`、`chunking.py`、`embedding.py`、`db.py`：导入与向量存储。
- `app/acl.py`、`retrieve.py`、`generate.py`：权限、检索与引用回答。
- `app/tools.py`、`orchestrator.py`、`knowledge_loop.py`：工具护栏、固定编排与自主循环。
- `app/main.py`、`identity.py`、`service.py`、`audit_store.py`：HTTP、认证和持久化审计。
- `app/tasks.py`、`task_agent.py`、`reimbursement.py`：持久任务、恢复执行和报销规则。
- `sql/schema.sql`：语料、审计与报销表；保留旧审计库的归属列迁移。
- `docs/adr/`：设计决策；[架构说明](docs/architecture.md)描述当前调用关系。

## 当前边界

这是演示级服务：静态 token 尚无过期和自动轮换，没有连接池、限流或增量文件监听。
默认单进程，每个进程单独加载模型。多租户组继承和通用任务规划尚未实现。

本地 embedding 不把文档发给外部服务；使用 DeepSeek 时，问题和检索片段会发送给生成接口，
自主检索还会发送本次已积累的证据。`openai` embedding 会发送待嵌入文本。
引用校验检查编号与证据集合，不能形式化保证模型的每句结论均由原文支持。
