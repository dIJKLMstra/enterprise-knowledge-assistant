# ADR 0004: Agent 外壳最小版的工具调用与可审计轨迹

## 状态

已接受（2026-10-27）。本 ADR 只覆盖 W3 的第一个落地点：**工具接口 + guardrail 透传 +
轨迹留痕**。LLM 侧的 planner / 循环 / 重试不在本 ADR 范围内（见「明确不做」）。

## 背景

W2 的内核已经闭环：检索、ACL、带引用生成各自可用，`retrieve_and_answer()` 是同步的
组合入口。W3 要把它们包进「Agent 外壳」，而外壳的第一件事不是让模型自主决策，而是
**把一次工具调用变成一个可被追问的对象**。

面试和被审计时会被问的四个问题：

1. 模型传了什么？（模型输出不可信，必须原样留底）
2. 调了哪个工具、第几次？
3. 返回了什么？（不是「成功了」，而是具体哪些 chunk、哪些引用）
4. **凭什么这个身份能看到这些？**

第 4 个问题 W2 答不了 —— 因为 ACL 在 SQL 里，调用完就没了。所以轨迹必须把
「用的哪个身份」和「实际返回的文档标签」一起记下来。

## 决策

### 一、轨迹的最小单位是「一次尝试」，不是「一次成功」

```python
@dataclass(frozen=True)
class AuditEvent:
    call_index: int                     # 第几次调用，从 0 起，单调递增
    tool: str                           # 工具名
    model_args: dict                    # 模型原始参数，未经清洗
    validated_args: dict | None         # 通过 schema 校验后的参数；被拒时为 None
    principal_tags: tuple[str, ...]     # guardrail 注入的身份，模型不可改
    decision: str                       # ok | denied | invalid_args | error | capped
    reason: str                         # 人可读的判定理由
    summary: dict                       # 输出摘要（chunk id / 分数 / 引用映射 / 摘要哈希）
    elapsed_ms: float
```

**被拒绝的尝试必须留痕**，且 `decision != "ok"`。这是整个设计里最关键的一条：
如果 guardrail 拒绝后不记录，轨迹就只留下了成功路径 —— 恰好把攻击证据删掉了。
一个「模型试图在参数里塞 `groups: ["hr"]`」的事件，比十条正常检索更有审计价值。

四条可审计性要求：

- **append-only**：`ToolRunner.events` 只追加，不修改、不删除。返回**深拷贝** ——
  `frozen=True` 只挡字段赋值，挡不住 `events[0].model_args["query"] = ...` 这种
  改字段内 dict 的路径。参数白名单 `TOOL_SPECS` 也用 `MappingProxyType` + `frozenset`
  冻结：能被 import 它的人加一个 `groups`，guardrail 就不是 guardrail 了。
- **一次尝试一条**：包括参数非法、越权、超出调用上限
- **JSON 可序列化**：能直接落盘 / 进日志 / 贴进工单，不需要额外解释
- **不含密钥**：参数里只有问题文本和 id，没有 api key

### 二、四个字段对应四个追问

| 追问 | 落在哪里 |
| --- | --- |
| 模型传了什么 | `model_args`（原始）+ `validated_args`（校验后） |
| 调了哪个工具、第几次 | `tool` + `call_index` |
| 返回了什么 | `summary`：`chunk_ids` / `scores` / `citation_map` / `result_count` |
| 凭什么能看到 | `principal_tags` + `summary["acl_tags_seen"]` + `summary["acl_filter"]` + `summary["acl_postcheck"]` |

`acl_filter` 记的是常量 `"where-before-limit"`：它不是「这次有没有过滤」的运行时判断，
而是声明「过滤发生在 SQL 的 WHERE 里、先于 LIMIT」这一事实。写成布尔值会误导 ——
读者会以为 ACL 可能在应用层做。

`acl_tags_seen` 来自**实际返回的片段**，不是把身份回显一遍（否则这一栏永远等于
`principal_tags`，等于没有证据）。`acl_postcheck` 是第二道防线的实际结果。

`summary` 里不存答案正文，只有 `answer_chars` 与 `answer_sha256`：审计日志不该
成为第二个数据泄露面，但又必须能证明「这条记录对应的是当时那段回答」。

**截断是双向的**：模型能在 JSON 参数里放任意长的**键**，所以 `_trim_for_audit`
对键和值都截；`tool` 与 `reason` 也过 `_clip`。只截值的话，一条记录能被单个超长键
撑到上限的 25 倍（实测 100KB vs 4KB）。截断标记以 `\x00` 开头，用户输入里的
`\x00` 会被转义成可见形式 —— 所以轨迹里出现的标记只可能来自工具自己，不可能是
模型伪造的。

### 二点五、第二道防线：工具层复核 ACL

主保证在 SQL 的 `WHERE` 里，但那是另一层代码。一旦它回归、被改错，或者有人给
工具层接了一个绕过 WHERE 的检索实现，工具层必须自己拦住：

```python
leaked = [item for item in results
          if not (set(item.acl_tags) & set(self._ctx.principal_tags))]
if leaked:
    self._last_results = []
    raise PermissionDenied("检索层返回了无权访问的片段，已丢弃整批结果")
```

**整批丢弃，不逐条剔除**：逐条剔除会把「检索层已经坏了」这件事隐藏起来，
用户看到的是一个少了几条的正常结果。

没有这道复核，「ACL 在工具路径上成立」就完全依赖 `retrieve` 自己 ——
而 `tests/test_tools.py` 用假 `retrieve` 测外壳，恰好测不到这一层。

### 三、两个工具，参数白名单，身份只从 guardrail 来

```
search_documents(query: str, top_k: int = 5) -> chunks
answer_with_citations(question: str, chunk_ids: list[int]) -> Answer
```

**工具签名里没有 groups / principal / acl 之类的参数，一个都没有。** 身份只存在于
`ToolContext.principal_tags`，由调用方在构造 `ToolContext` 时注入，模型看不到、
也传不进来。

三条强制点（代码里都是显式的，不靠约定）：

1. **参数白名单**：每个工具声明自己接受的键。模型参数里出现白名单之外的键
   （典型：`{"query": "...", "groups": ["hr"]}`）→ 该次调用不执行，
   `decision="invalid_args"` 并抛 `InvalidToolArgs`。这是「模型不能在工具参数里
   拓宽权限」的机制，不是注释。`args` 容器本身不是 dict、或工具名不是字符串，
   同样记 `invalid_args` 再抛 —— 拒绝必须留痕。
2. **身份不可覆盖**：`ToolContext` 在构造时把 tags 规范化并存为不可变元组；
   工具函数从 ctx 读，不从参数读。
3. **引用封闭**：`answer_with_citations` 的 `chunk_ids` 必须 ⊆ 上一次
   `search_documents` 返回的 id 集合，否则 `denied`。这条防的是模型编一个
   不存在的 chunk id 去「引用」库里另一份文档。
   边界：空列表合法（→ 如实拒答）；重复去重；**上限 20 条**（可用 id 本来不会
   超过 `top_k`，没上限时模型可以传 2 万条把校验拖成秒级）；检索失败会清空窗口。

另外两条边界：

- `principal_tags=()` → 检索直接返回 0 行（W2 的 fail-closed 语义原样继承），
  不是报错，也不是降级成 public
- 硬上限 **2 次工具调用**：第 3 次 → `decision="capped"`，不再执行。
  被拒绝的尝试**也占一次预算**，否则模型可以靠不断被拒来避开上限。

### 四、`principal_tags` 改为必填

`retrieve()` 与 `retrieve_and_answer()` 的 `principal_tags` 去掉默认值 `None`。

理由不是风格：默认值让「忘了传身份」在类型层面看不出来，结果是静默降级成
public-only —— 不是权限泄漏，但**会让调用方以为自己做了鉴权，实际上什么都没验**。
去掉默认值后，漏传是一个 `TypeError`，在第一次运行就炸，而不是在生产日志里慢慢发现。

显式传 `None` 仍然允许，语义是「调用方明确表示没有身份」→ public。**「没传」和
「显式说没有」必须能区分**，这与 `--groups ""` 的既有语义一致。

### 五、未闭合 / 歧义 frontmatter 改为硬失败（fail-closed）

W2 的行为是：文件以 `---` 开头但没有闭合 `---` 时，`parse_frontmatter` 返回
`({}, 原文)`，于是走「无 frontmatter」的默认值 → **public**。

后果已经实测过：作者写了 `acl: hr`、漏掉收尾 `---`，文档变成公开，而且 `acl: hr`
那一行会跟着进 chunk、进 prompt、进引用上下文。这与 ADR 0003 的 fail-closed 相反。

同一个启发式还有第二种形态：文档以 `---` 水平线开头、后文又出现一条 `---`，
中间整段被当成 frontmatter 吃掉（实测丢 10 行正文），同样默认 public。

改法：`parse_frontmatter` 在四种情况下抛 `FrontmatterError`：

- 以 `---` 开头但全文没有闭合
- 块内出现既不是空行、不是 `#` 注释、也不是 `key: value` 的行（说明它不是元数据，
  是正文被误判）
- 块超过 20 行
- 首行（忽略前导空行）以 3 个以上 `-` 开头但不是恰好 3 个（`----` 是笔误还是分隔线？不猜）

容忍的噪声：BOM、前导空行、行内前导空白。这三种不携带语义，跳过它们不会让任何
文档「变成」公开或私有。早期版本用 `text.startswith("---")` 判断，首行是
`  ---` 或空行时会判成「无 frontmatter」→ 默认 public，而 `acl: hr` 那行进了
chunk —— 这与本 ADR 要修的是同一类 fail-open。

`ingest` 侧不吞异常：该文件记为 `failed`，批次继续，退出码非 0。**宁可这个文件
不入库，也不能让它在没人察觉的情况下变成 public。** 失败是可发现的故障，
静默公开是事故。

保留行为：空块 `---\n---\n正文` 合法（meta={} → 默认标签）；`#` 注释与空行跳过。

已知残余（写在这里而不是假装没有）：

- `---` 紧接一个 `#` 标题再紧接 `---` 时，标题会被当作注释吃掉
- 块内形如 `Q: 年假多少天` / `A: 10 天` 的连续正文行会被当成元数据键值对，
  从此不进索引

两者都是**内容丢失**而非权限泄漏，方向是安全的（宁可少索引，不可多公开）。
真要修需要引入 YAML 解析器并把 key 收敛到白名单，与「不引入依赖」的既定取舍冲突，
留待需要时再评估。

## 明确不做（W3 最小版边界）

- 无 planner、无自主重试、无循环；工具序列由调用方（或后续的模型）给出
- 不接 web / 文件系统 / MCP
- 不做 FastAPI 端点；CLI 先行
- 不做流式、不做多轮会话记忆
- 不做 chunk 级 ACL（仍是文档级标签）

## 代价

- **每次调用多一次事件对象**：内存与日志体积增加，可接受（一次问答 ≤ 2 条）
- **参数白名单要维护**：加工具时必须同时更新白名单，否则新工具的参数全被判非法。
  这是有意的摩擦 —— 加工具本来就应该是一次显式决策。
- **未闭合 frontmatter 从「能入库」变成「入库失败」**：存量文档可能因此报错。
  这是期望行为，但要提前通知使用方。
- **审计里不存答案正文**：只能证明「这条记录对应某段回答」（靠哈希），
  不能直接查看说了什么。需要正文时得回查生成日志。这是刻意的取舍。
- **`principal_tags` 必填会让现有调用方立刻报错**：本项目内目前只有 CLI 与测试，
  已一并更新。

## 验证方式

`tests/test_tools.py`：

- 模型在参数里塞 `groups` → `denied` + `invalid_args`，且该事件出现在轨迹里
- 空身份 → 检索 0 行，`decision="ok"`，`result_count=0`（fail-closed 不是报错）
- 引用未检索到的 chunk id → `denied`
- 第 3 次调用 → `capped`，不执行
- 轨迹 JSON 可序列化，且每条都含四个字段组

`tests/test_tools.py` 的变异守护（`scripts/mutate_check.sh` 里登记了 15 条工具层变异，
总数由脚本自己 `grep -c '^try '` 数出来，不硬编码）：

- 去掉 ACL 复核 / 关掉参数白名单 / 关掉引用封闭 / `acl_tags_seen` 改成回声
  / 摘要变常量 / 关掉长度上限 / 审计的值·键·工具名分别不截断 / 截断标记可伪造 /
  `min_score` 写死 / 轨迹可被就地篡改 / 白名单可变 / 空身份跳过复核
  → 都必须有测试变红

`tests/test_acl.py` / `tests/test_ingest.py`：

- 未闭合 → `FrontmatterError`；块内含正文行 → `FrontmatterError`；21 行 → 拒绝
- 首行空行 / 前导空格 / BOM 之后仍能正确识别 frontmatter
- `----` → `FrontmatterError`
- 正好 20 行 → 通过（边界值，改成 `>=` 会误杀）
- 正常 frontmatter / 空块 / 注释 行为不变
- `--dry-run` 有文件校验失败时退出码为 1
