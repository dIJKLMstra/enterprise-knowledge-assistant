# HTTP 服务与差旅报销 Demo

状态：**可演示的服务，不是生产级**。这是本文件反复强调的一句话，下面每节都会说明
它在哪里不达标。

## 一、这一块补了什么

| 项 | 之前 | 现在 |
| --- | --- | --- |
| 交互方式 | `app.agent` 命令行 | `POST /v1/ask` HTTP |
| 身份 | `--groups public,finance` **调用方自报** | 服务端从 `Authorization` 解析 |
| 轨迹 | 打印到 stdout，请求结束即失 | `audit_runs` / `audit_events` 落库 |
| 部署 | 手动 `docker compose up -d` 起库 + 本机 venv | `docker compose up` 起库 + 服务 |

### 为什么身份这一项最要紧

`--groups` 在本机跑自己的脚本时没问题。一旦做成 HTTP 服务，它就是**完全的越权漏洞**：
任何人带 `--groups public,finance` 就能看财务制度。

所以这次不是"加个接口"，是把身份的来源换掉了：**只能从凭据推导，绝不从请求体读**。

这条不变量靠三层机制保证，不是靠变量命名或者代码注释：

1. `app.identity.resolve()` 的签名只有 `(authorization, table)`，没有业务参数位；
2. 请求体模型 `extra="forbid"` —— 塞 `groups` / `principal_tags` / `acl` 直接 422；
3. 测试 `tests/test_api.py::BodyWhitelistTest` 四条，逐字段断言被拒。

第 2 条是关键：如果只是"读了但不用"，代码评审时看不出来；`extra="forbid"`
是结构性的，多一个字段就进不来。

## 二、接口

```
GET  /health              存活 + 库连通性（库挂了返回 503）
POST /v1/ask              问答，mode=fixed（默认）或 loop，需要 Bearer 凭据
GET  /v1/traces/{id}      取回一次问答的完整轨迹
```

`POST /v1/ask` 响应（实测 × 字段结构）：

```json
{
  "request_id": "96ddf562...",
  "answer": "现有资料未覆盖：给定片段均为办公设施与工位管理…",
  "refused": true,
  "unsupported": false,
  "generated": true,
  "model": "deepseek-flash",
  "citations": [{"index": 1, "source": "expense-policy.md", "chunk_index": 0, "score": 0.81}],
  "invalid_refs": [],
  "latency_ms": 2312.4,
  "tokens": {"prompt": 1258, "completion": 38},
  "trace": [{"call_index": 0, "tool": "search_documents", "decision": "ok", "reason": "执行完成"}]
}
```

引用里给 `source`（文件名）与 `chunk_index`，**不给 `chunk_id`**：内部主键在重灌语料后
会漂移，对外暴露没有意义，还会诱导调用方拿它做缓存键。

## 三、实测（2026-11-12）

```
1. /health                    200  {"status":"ok","embedding":"BAAI/bge-m3","generator":true,"principals":3}
2. 无凭据                      401
3. 请求体塞 groups=["hr"]      422  extra_forbidden
4. public 问年假               200  refused=true，引用空，trace 两步都 ok
5. hr 身份看别人的轨迹          403
6. 本人看自己的轨迹             200
7. finance 问住宿标准           200  refused=false，引用 expense-policy.md，答「一线城市 600 元」
```

第 4 条同时验证了三件事：ACL 生效（public 看不到 hr 制度）、拒答是诚实拒答、
轨迹两步都执行（「两步都跑了」本身可审计）。

## 四、这个过程中抓到的真 bug

### 审计被调用方 rollback 抹掉

第一次实测第 5、6 步都返回 404，`POST /v1/ask` 却返回 200。

原因：服务层在同一条连接上先做了只读检索，psycopg 已经开了隐式事务。此时
`with conn.transaction()` 会**退化成 savepoint**，退出时只 `RELEASE` 不 `COMMIT`；
路由层随后为了清掉检索事务而 `rollback()`，把刚写的审计一起回滚了。

症状极具迷惑性：接口返回 200、日志无异常、只是查不到记录。

修法：`audit_store.record()` 开头显式 `conn.commit()` 清掉检索事务，再开新事务。
检索是只读的，先提交没有副作用。

回归测试 `test_survives_caller_rollback` 复现了这条路径：造一个未提交事务 → 写审计 →
rollback → 断言仍能读到。

## 五、明确达不到生产级的地方

写在这里，免得被当成"已完成"：

1. **凭据是环境变量里的明文静态 token**，无过期、无轮换、无签名。`docker inspect` 能看到。
   生产应换 OIDC/SSO 签发的 JWT。替换点只有 `app/identity.py` 的 `resolve()`。
2. **没有连接池**。每请求 `connect()` 一次，按请求隔离事务。演示流量够用，更高并发需要连接池。
3. **单进程 uvicorn**。多 worker 只会让每个 worker 各加载一份 2GB 模型。要扩得拆出
   独立推理服务。
4. **轨迹归属绑定发起凭据**。同组不同凭据不可互读；凭据轮换后不能读取原凭据的轨迹。
   启动时自动添加审计归属列，旧记录没有可信归属，HTTP 读取返回 403。
5. **没有按用户限流**。loop 有执行预算、进程级并发上限和断开取消；
   fixed 模式仍按生成客户端自身的超时与重试执行。
6. **镜像不含模型**，首次启动要下载 2GB。`HF_CACHE_DIR` 挂宿主缓存可避免重复下载，
   但新机器第一次仍然慢。
7. **`docker-compose.yml` 里默认 `EKA_PRINCIPALS=demo-token=public`**，只给 public。
   这是故意的：默认值不应该把权限放大。演示 finance/hr 要自己加 token。

## 六、怎么起

```bash
# 1. 准备凭据（写进 .env，不要写进 compose）
cat >> .env <<'EOF'
EKA_PRINCIPALS="tok-demo=public;tok-fin=public,finance;tok-hr=public,hr"
EOF

# 2. 起
docker compose up -d
docker compose logs -f api        # 首次会先下载 bge-m3，约 2GB

# 3. 验
curl -s localhost:8000/health
curl -s -X POST localhost:8000/v1/ask \
  -H "Authorization: Bearer tok-fin" -H 'Content-Type: application/json' \
  -d '{"question":"去上海出差酒店一晚限多少钱"}'
```

容器启动时会先 `app.ingest data/samples`（幂等，未变化的跳过约几秒），
再起 uvicorn。`EKA_SKIP_INGEST=1` 可跳过。

## 七、测试

单元与集成测试统一通过 `python -m unittest discover -s tests -v` 执行。
未设置 `EKA_TEST_DATABASE_URL` 时，数据库测试会明确跳过。

- `tests/test_identity.py`：凭据解析、格式与身份边界。
- `tests/test_api.py`：HTTP 状态码、请求体白名单与轨迹访问。
- `tests/test_service_db.py`：审计落库、正文存储开关、失败留痕和回滚后的持久性。
- `tests/test_service_identity_adversarial.py`、`tests/test_trace_ownership.py`：同组不同凭据的隔离与对抗回归。
- `scripts/mutate_check.sh`：在临时副本中破坏护栏，检查现有测试能否检出；需测试数据库。

## 八、差旅报销 Agent

使用具有 `finance` 标签的 Bearer 凭据，并先把 `data/samples/expense-policy.md` 入库。
服务启动后会从 PostgreSQL 领取已排队的任务。所有接口都使用同一枚凭据；同组的其他凭据
无法读取任务。凭据轮换后，原任务仍归原凭据。

1. `POST /v1/tasks` 传 `{}`、部分 `details` 或自然语言 `description`，收到
   `202` 和 `task_id`。配置 DeepSeek 时，Agent 可以根据缺失字段从描述中提取候选值。
2. `GET /v1/tasks/{id}` 轮询。如果返回 `needs_input`，按 `questions` 填写
   `POST /v1/tasks/{id}/input`，同时传当前 `revision` 和待补充的 `details`。
   以下示例适用于两天的上海出差：

   ```json
   {
     "revision": 1,
     "details": {
       "destination": "上海",
       "city_tier": "first_tier",
       "days": 2,
       "hotel_nightly_cents": [70000],
       "local_daily_cents": [18000, 10000],
       "meals_provided": false
     }
   }
   ```

   金额单位为分，市内交通每天都要填写，无费用的当天填 0。无住宿填空数组。
   `city_tier` 可取 `first_tier`、`new_first_tier`、`other`。当天往返再填写
   `same_day_minutes`。
3. 看到 `awaiting_confirmation` 后，检查草稿中的行程、金额和证据。确认时向
   `POST /v1/tasks/{id}/confirm` 传 `{"revision": 3, "confirm": true}`，以轮询
   返回的草稿版本为准。如需更正，通过 `/input` 提交当前版本及结构化字段，等待重新起草。
4. 继续轮询，`submitted` 会带模拟回执。同一版本的确认可以重发，后台提交最多尝试
   3 次，数据库按 `task_id` 保证只创建一条回执。失败状态携带 `error`。

每个任务最多 24 个工具步骤和 12,000 个模型 token，每次后台执行窗口为 20 秒。
模型调用前会按 UTF-8 输入和输出上限预留预算，成功后按模型返回的用量结算。
同一执行窗口内相同工具与参数会被拦截，提交的有限重试走同一幂等键。
`evidence` 记录工具结果、上游步骤、政策版本、片段标识和行程字段来源。
读取任务、补充信息和提交都会校验政策访问权限及版本。

预算覆盖中国大陆单目的地常规差旅的住宿、餐补与市内交通。城市等级由用户确认。
计算规则绑定当前已审核的样例政策版本，政策正文更新后需同步复核计算规则及版本指纹。

## 服务身份永久回归

设置 `EKA_TEST_DATABASE_URL` 指向独立测试库，然后运行：

```bash
PYTHON=.venv/bin/python bash scripts/check_service_identity.sh
```

包含 11 条评审对抗测试及身份、API、审计和所有权回归；未配置数据库时直接失败。
GitHub Actions 在每次 push/PR 跑同一脚本。问题文本含 NUL 返回 422，非 ASCII Bearer 返回 401。

## 自主检索 HTTP

`POST /v1/ask` 增加 `mode`，默认 `fixed` 保持单次检索与回答；`loop` 允许模型继续检索。
两者共用 Bearer 身份、引用响应和凭据级轨迹归属。HTTP 不接受 `groups` 或预算覆盖字段。
没有生成模型时，fixed 可以摘录原文；loop 返回 503，并留下 model_unavailable 记录。

成功响应增加 `mode`、`stop_reason=completed`；`tokens.prompt/completion/total` 是确认用量，
loop 包括所有规划调用和最终回答。`budget_used` 包含未取得可信用量的调用预留，
`complete=false` 表示不能把确认用量当作完整实际消耗。

失败响应的 `detail` 是包含 `message`、`request_id`、`stop_reason` 的对象，
`X-Request-Id` 同步返回。`GET /v1/traces/{request_id}` 可查询失败前的工具事件、
模式、停止原因、确认用量及 budget_tokens。规划失败发生在工具调用前时，事件列表可以为空。

| 状态码 | 原因 |
| --- | --- |
| 409 | evidence_changed：已检索片段内容、路径或 ACL 变化，结果已丢弃 |
| 503 | model_unavailable、loop_busy、model_busy |
| 504 | timeout：总执行预算或数据库语句超时 |
| 502 | step_limit、token_limit、repeated_call、invalid_action、model_error 等 |
| 499 | cancelled：客户端已断开，服务器完成取消审计（断开的客户端收不到响应） |

默认返回一次性 JSON。调试者发送 `Accept: application/x-ndjson` 可获取实时步骤，最后一条事件为 `answer` 或 `error`。
loop 默认最长 90 秒，代理和客户端应留出连接及审计时间。
取消信号在模型/embedding 等待期间每 100ms 检查；单次数据库查询最多等待 5 秒。
已经在外部执行的调用无法强行撤销，但不会继续使用其迟到结果，其并发槽位保留至调用结束。
模型等待期间不持有语料表共享锁，更新可以并发完成；每次发送证据及返回答案前重新校验。
这些检查无法撤回在权限变更前已发送的模型输入。

启动时幂等增加 mode、stop_reason、budget_tokens 审计列，无需重建语料或清空旧记录。
新增数据库回归见 `tests/test_loop_service_db.py`，覆盖并发写入、失效证据、累计用量和归属隔离。
