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

CLI 的 groups 是本机演示身份。HTTP /v1/ask 仍然采用原有固定序列。
循环最多8次工具调用，执行窗口90秒，模型预算24000 tokens，覆盖决策和最终回答。
工具执行前后检查截止时间，模型等待有截止超时；同步 embedding 的在途调用使用其自身超时。
重复查询会停止。失败时打印已执行工具轨迹和停止原因。
跨轮证据仅保存在本次 runner 中，回答只能选择其中最多20个片段。
引用审计的 search_origins 记录片段来自哪些检索调用。

本次调用期间对文档表和片段表持有共享锁，以保持内容及权限一致。
CLI 关闭事务后释放锁；较长调用可能延迟并发入库操作。
