# HTTP 服务与差旅报销

服务启动方式、凭据配置和接口列表见 [README 的 HTTP 服务一节](../README.md#http-服务)。

## 差旅报销流程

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

脚本要求独立测试库，覆盖身份解析、请求校验、审计落库、回滚后的持久性及同组凭据隔离。
GitHub Actions 在每次 push/PR 跑同一脚本。问题文本含 NUL 返回 422，非 ASCII Bearer 返回 401。

## 自主检索 HTTP

`POST /v1/ask` 的 `mode` 默认为 `fixed`，执行一次检索与回答。设为 `loop` 时，模型可根据已有证据继续检索。
两者共用 Bearer 身份、引用响应和凭据级轨迹归属。HTTP 不接受 `groups` 或预算覆盖字段。
没有生成模型时，fixed 可以摘录原文；loop 返回 503，并留下 model_unavailable 记录。

成功响应包含 `mode` 和 `stop_reason=completed`。`tokens.prompt/completion/total` 是确认用量，
loop 包括所有规划调用和最终回答。`budget_used` 包含未取得可信用量的调用预留，
`complete=false` 表示不能把确认用量当作完整实际消耗。

失败响应的 `detail` 是包含 `message`、`request_id`、`stop_reason` 的对象，
`X-Request-Id` 同步返回。配置了调试权限的发起凭据可以通过 `GET /v1/traces/{request_id}` 查询失败前的工具事件、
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
数据库回归见 `tests/test_loop_service_db.py`，覆盖并发写入、失效证据、累计用量和归属隔离。
