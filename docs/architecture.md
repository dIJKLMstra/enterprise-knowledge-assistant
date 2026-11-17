# Architecture

## 当前入口与调用关系

```text
文档 → ingest → chunking → embedding → PostgreSQL documents / chunks

app.ask CLI → retrieve → generate
app.agent CLI → run_fixed_sequence → ToolRunner → search → answer
app.agent --loop → run_knowledge_loop → EvidenceRunner → 模型选择检索或回答

HTTP /v1/ask → identity → service → run_fixed_sequence → audit_store
HTTP /v1/traces → identity → 按凭据指纹校验归属 → audit_store
HTTP /v1/tasks → identity → tasks 队列 → task_agent → ReimbursementTools
```

固定编排仍服务于 HTTP 问答和默认 Agent CLI。自主检索由 `app.agent --loop` 启用，
使用同一工具层并累积任务内证据。报销任务使用独立的持久队列和工具集合。

## 数据与权限

- `ingest.py` 用内容 hash、embedding 参数、切分参数及 chunker 版本判断是否重嵌。
  ACL 单独更新，不参与向量签名。
- `retrieve.py` 在 SQL 的 WHERE 中按 `documents.acl_tags` 过滤，再排序和 LIMIT。
  相似度阈值在返回后过滤，不补足 top-k。
- `ToolContext` 绑定身份；工具参数不允许携带身份字段，工具层再次检查返回片段 ACL。
- 固定编排的引用必须来自上一轮检索；自主循环的引用来自本次 runner 累积的授权证据。
- `generate.py` 检查引用编号，记录越界引用；拒答按文本判定，可同时包含合法引用。
- HTTP 只信任 Bearer 凭据解析的身份，拒绝请求体自报标签。CLI 标签用于本地调试。

## 审计与任务

`audit_runs` / `audit_events` 保存问答结果摘要及工具事件，成功和编排失败都留痕。
答案正文默认不存，按配置选择保存。轨迹按完整凭据指纹隔离，旧记录没有可信归属时拒绝读取。
`schema.sql` 的幂等归属列迁移仍用于已有数据库，不能当成无用的旧代码删除。

报销任务状态与步骤写入 PostgreSQL。worker 用 `FOR UPDATE SKIP LOCKED` 领取任务；
任务更新与步骤证据在同一事务提交。任务暂停等待输入或确认后可恢复，更新需匹配 revision。
计算规则绑定已审核的样例政策 hash；政策或访问权限变化会阻止继续执行。
模拟提交以 task_id 保证幂等，并设有限重试。

## 执行边界

- 固定编排默认两次工具调用，共享审计轨迹与调用预算。
- 自主检索默认 8 步、90 秒、24,000 token；重复调用或预算耗尽会中止。
- 报销任务最多 24 步、12,000 token，每次 worker 执行窗口 20 秒。
- 服务启动时加载并共享 embedder；每个 HTTP 请求单独连接数据库。
- 自主检索运行期间锁定 documents/chunks 的证据快照，调用方负责结束事务。
- 本地 embedding 使用 bge-m3；生成接口会接收问题和可见片段，自主循环会发送累计证据。

## 验证与设计记录

单元测试覆盖解析、引用、工具参数、执行上限与 CLI；数据库测试使用临时 schema，
验证 SQL ACL、导入生命周期、审计持久化、任务与凭据归属。
服务身份回归由 `.github/workflows/service-identity.yml` 在 push/PR 执行。
语义质量评测保存在 `docs/eval/`，历史基线须与当前运行结果区分。

早期选型与工具契约见 `docs/adr/0001` 至 `0005` 对应的 Markdown 文件。
ADR 中的阶段范围描述是当时的决策记录；当前功能以本页及 README 为准。
