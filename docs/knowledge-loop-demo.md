# 自主检索问答 Demo

在项目根目录运行。先用离线演示观察过程，无需数据库或 API key。

```bash
.venv/bin/python scripts/demo_knowledge_loop.py
```

问题是“项目 A 为什么延期？请继续追查阻塞依赖的具体原因”。第一份周报提到依赖组件 B，第二份发布记录说明 B 的回归测试失败。
终端按顺序展示检索 A、检索 B、结合两份证据回答。离线模式的模型回复是预设样例。

配置好项目 .env 中的 DEEPSEEK_API_KEY 后，可以让真实模型决定查询及停止时机。

```bash
.venv/bin/python scripts/demo_knowledge_loop.py --live
```

这个模式使用真实模型和两份内置资料，查询命中按“项目 A”“组件 B”关键词匹配。
模型自行选择查询次数、关键词及引用。多轮检索次数由模型决定，因此可能与离线输出不同。

连接项目现有数据库和已入库知识，使用 CLI 的 --loop 开关。

```bash
.venv/bin/python -m app.agent "你的问题" --groups public,hr --loop --trace
```

CLI 的 groups 是本机演示身份。HTTP 使用 Bearer 凭据，并传 `mode=loop`：

```bash
curl -s -X POST localhost:8000/v1/ask \
  -H 'Authorization: Bearer tok-hr' -H 'Content-Type: application/json' \
  -d '{"question":"你的问题","mode":"loop","top_k":5}'
```

循环默认最多 8 次工具调用、90 秒、24,000 tokens，覆盖规划和最终回答。
模型与 embedding 的等待都受执行预算约束，HTTP 断开会通知执行器取消。
重复查询会停止；失败保留已执行工具轨迹、停止原因和用量，HTTP 返回可查询的 request ID。
跨轮证据只在本次 runner 中累积，回答最多选择 20 个片段；search_origins 标识各检索来源。

每次数据库读取使用短事务，模型运行期间不锁定语料表。
模型接收证据前和最终答案返回前重新检查内容与权限，变化时中止并丢弃答案。
离线 demo 使用内置不可变资料和模拟数据库响应，不验证真实数据库的并发行为；
该部分由 `tests/test_loop_service_db.py` 验证。
