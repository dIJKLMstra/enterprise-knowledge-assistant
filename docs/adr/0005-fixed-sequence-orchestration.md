# ADR 0005: 固定序列编排（search_documents → answer_with_citations）

## 状态

已接受（2026-10-29）。W3 的第二块：把 ADR 0004 的两个工具按**硬编码顺序**串起来，
两步共享同一条审计轨迹。planner / 模型选工具 / 重试仍然不做。

## 背景

ADR 0004 交付了工具层，但每次问答仍要调用方手写两行：

```python
hits = runner.call("search_documents", {"query": q, "top_k": 5})
answer = runner.call("answer_with_citations",
                     {"question": q, "chunk_ids": [h.chunk_id for h in hits]})
```

这段样板有两个问题：

1. **顺序是口头约定**：任何人都可以先 answer 后 search，或只调一个；
2. **轨迹是隐式的**：`runner` 由调用方持有，一旦换一个 runner，两次调用就落在
   两条轨迹里，"这次回答依据的是哪次检索"只能靠时间戳猜。

W3 的目标是让外壳可审计，而审计的第一个问题是**这次回答对应哪次检索**。
所以在接 planner 之前，先把顺序和轨迹固定下来。

## 决策

### 一、序列是模块级常量，不是参数

```python
FIXED_SEQUENCE = ("search_documents", "answer_with_citations")
```

`run_fixed_sequence()` 按这个常量调用。**调用方不能传入自己的序列**，也没有
`steps=` / `plan=` 参数。想加第三步，必须改这个常量并改测试 —— 这是刻意的摩擦：
序列变化是一次设计决策，不应该是一次调用参数。

### 二、两步共享同一个 `ToolRunner`

```python
tools = runner if runner is not None else ToolRunner(ctx)
chunks = tools.call(FIXED_SEQUENCE[0], {"query": question, "top_k": top_k})
chunk_ids = [item.chunk_id for item in chunks]
answer = tools.call(FIXED_SEQUENCE[1],
                    {"question": question, "chunk_ids": chunk_ids})
```

轨迹共享不是"把两条 JSON 拼起来"，而是**同一个 append-only 列表**：
`call_index` 连续（0、1），第二步的 `call_index` 恰好等于第一步的
`summary["search_call_index"] + 1`。调用预算也共享 —— 传一个已经用过 1 次的
`runner` 进来，第二步会被 `capped`，而不是偷偷重置预算。

`run_fixed_sequence()` 可以在已有 runner 上继续（例如同一会话先手动检索过一次），
此时轨迹从既有长度继续，不会另起一条。

**复用 runner 时 `ctx` 必须就是 runner 绑定的那一个**，否则抛 `ValueError`。
实测：传 `(public,)` 的 ctx + `(public,hr)` 的 runner，回答会按 `(public,hr)` 生成，
而调用方只会看到自己传的是 `public` —— 身份没有被绕过（轨迹如实记录了真实身份），
但这是一处会让审计者误读的陷阱。`ToolRunner.ctx` 暴露绑定上下文供这层做同一性校验。

### 三、第二步的参数完全来自第一步的输出

`chunk_ids` 取自 `search_documents` 的返回值，调用方和模型都不能插话。
这让引用封闭（ADR 0004）在编排路径上成为默认行为，而不是调用方要记得遵守的约定。

**空结果仍然走第二步。** 0 命中不是"跳过回答"，而是把空列表交给
`answer_with_citations`，产出如实拒答。两条事件都在，`refused=true`，
退出码 0（拒答是护栏生效，不是失败）。"两步都执行了"本身是可审计的事实。

### 四、失败时轨迹挂在异常上

任何一步抛 `ToolFailure`，编排抛 `OrchestrationError`，异常对象带
`events` 与 `trace_json()`：

```python
try:
    result = run_fixed_sequence(ctx, question)
except OrchestrationError as exc:
    log(exc.trace_json())   # 失败的那次调用同样可查
```

失败时轨迹不可查，等于最需要审计的那次调用恰好没有记录 —— 与 ADR 0004
"拒绝也要留痕"是同一条原则。

### 五、编排层不做参数预校验

`question` / `top_k` 的合法性直接交给工具层的白名单与取值检查。编排层如果先
`if not question: raise`，被拒的调用就绕过了 `AuditEvent`。所有拒绝路径必须
经过 `ToolRunner.call()`，这是"拒绝也要留痕"能成立的前提。

### 六、CLI：`app.agent`

```
python -m app.agent "员工年假怎么计算" --groups public,hr
python -m app.agent "员工年假怎么计算" --groups public,hr --trace   # 完整 JSON 轨迹
```

答案的渲染与退出码判定复用 `app.ask`（`render` / `exit_code`），避免两套
"什么算失败"的语义漂移。`app.ask` 保持原样：它是无轨迹的直连路径，用于对照。

装配代码（settings / embedder / generator / conn）与 `ask.py` 有重复。没有抽
公共 helper，是因为两边的参数面不同，而且 `ask.py` 已在测试里被固定；在这个
阶段，重复 40 行比引入一个新的间接层更容易审查。等第三个 CLI 出现再抽。

## 明确不做

- **无 planner**：没有任何"根据问题决定调哪个工具"的逻辑
- **无重试**：检索失败就是失败，不在编排层重试
- **无循环**：固定两次，不多不少
- **无并行**：第二步依赖第一步的输出
- **不扩工具**：仍然只有 ADR 0004 的两个工具
- **不做多轮**：一次调用一个问题，没有会话记忆
- **不做 HTTP 端点**：CLI 先行

## 代价

- **序列写死**：问题需要"先查目录再查内容"这类多步策略时，必须改代码。
  这是本阶段的刻意边界，planner 是下一块的事。
- **空结果也调第二步**：0 命中时仍会走 `answer_with_citations`，但工具层
  `if generator is None or not picked` 会直接走抽取式拒答，**不会调用生成模型**。
  多出来的是零成本的本地调用，换来的是轨迹恒定两条。
- **CLI 装配重复**：见上，接受。
- **`--top-k` 上限与 `app.ask` 不同**：编排走工具层，因此受 `MAX_TOP_K=20` 约束；
  `app.ask` 直连 `retrieve()`，没有这个限幅。不为了两个 CLI 一致而放宽工具层护栏。

## 验证方式

`tests/test_orchestrator.py`（无数据库、无模型）：

- `FIXED_SEQUENCE` 恰好两个工具；实际执行顺序与常量一致，`call_index` 为 0/1
- 第二步收到的 `chunk_ids` 严格等于第一步返回的 id，且 `citation_map` 能还原
- 轨迹 JSON 可序列化，两条事件共享同一 `principal_tags`
- 0 命中仍执行第二步，`refused=true`，两条事件都是 `ok`
- 空问题 → 第一步 `invalid_args`，第二步不执行，异常带轨迹
- 检索抛错 → 一条 `error` 事件；生成抛错 → 两条事件（`ok` + `error`）
- 传已有 runner → 轨迹连续；预算共享，第 3 次 `capped`
- 非零偏移下 `answer.call_index == search.summary["search_call_index"] + 1`
- runner 与 ctx 身份不一致 → `ValueError`（不静默采纳任一方的身份）
- 返回的轨迹是深拷贝，修改它不能篡改 runner 历史

`tests/test_agent.py`（CLI，不跑检索）：

- 正常回答 / 如实拒答 → 退出码 0；有结论无依据 → 1；空问题 → 2
- 编排失败 → 退出码 2，且**仍然打印已有轨迹**（摘要与 `--trace` JSON 两种形态）
- 成功与失败路径上 `conn.close()` 都被调用；成功路径 `rollback()` 一次

`tests/test_orchestrator_db.py`（真 pgvector，默认跳过）：

- `public` 身份跑完两步，结果非空且不含 `hr.md`，引用集合等于引用∩检索（集合非空）
- `public,hr` 身份能命中并引用 `hr.md`
- 空身份 → 两步都 `ok`、0 命中、如实拒答（抽取式，不调模型）
- 轨迹保留 `where-before-limit` / `acl_postcheck=passed`

真实 CLI 的拒答判定有一个已知边界：模型输出「现有资料未覆盖」但同时又给
`[1][2]` 时，`generate.py` 的 `refused = not citations and is_refusal(text)`
会判为 `false`。evidence log 里 `--groups public` 那次就是这种情况，文本是拒答、
标志不是。编排层不参与该判定；收紧它属于生成层，不在本块范围。

真实端到端：`python -m app.agent "员工年假怎么计算" --groups public,hr --trace`
（本地 bge-m3 + pgvector + DeepSeek），输出见 `docs/evidence/orchestration-trace.log`。
