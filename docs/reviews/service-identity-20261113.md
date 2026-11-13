# 服务层身份评审 — 2026-11-13

对象：**7adadfcfa48c9fd79bbcf44719fefadc6880d369**（demo 部署）。以下生产代码行号均指冻结提交，不指 live 文件。通过 `git archive` 在 `/private/tmp/service-identity-7adadfc-review` 独立运行，未修改生产代码或已有未提交文件。仅交付本报告与 `tests/test_service_identity_adversarial.py`。

## 基线与结果

先跑 `tests.test_identity tests.test_api tests.test_service_db`：**41 条全部通过，0 跳过**。最初无数据库变量时有 7 条跳过，随后在独立数据库 `eka_identity_review_20261113` 补跑全部测试；没有使用 demo 业务库。使用 live `.venv` 的解释器和已安装依赖，但代码全部来自冻结副本。

新增对抗测试：**11 个方法，8 绿、3 红，合计 5 个失败断言，0 跳过**。红测试直接断言安全预期，未使用 expectedFailure。HTTP 使用 ASGI TestClient；数据库使用真实 PostgreSQL/psycopg。模型调用替换为固定成功/失败结果，不代表已验证模型推理或部署代理对特殊头的处理。

## 发现（按严重度）

### 1. 高：标签相同的不同凭据可读他人完整轨迹

- **证据：`app/main.py:196`、`app/main.py:206`、`app/main.py:210`**：取回轨迹后只比较 `principal_tags`，相同即返回全部内容，没有校验所有者。`app/main.py:191` 已明确注明同组互见，这是 demo 已知取舍，但不满足本次“不能看别人的轨迹”的要求。
- 复现：配置 `alice-secret=public;bob-secret=public`，真实落库 Alice 的记录；Alice 和 Bob 分别请求同一个 ID，均为 **200**，Bob 得到 Alice 的问题、事件及引用信息。前提是持有有效同组凭据且知道轨迹 ID；未发现 UUID 枚举捷径。
- **红测试**：`PersistenceAdversarialTest.test_same_tags_different_tokens_cannot_read_persisted_trace`，预期 Bob 403，实际 200。
- **建议**：引入独立、稳定且唯一的主体 ID，落库并按所有者授权，组标签继续只负责文档 ACL。不要直接把现有 `principal_name` 当唯一 ID：`app/identity.py:86` 只保存 token 前四字符，存在碰撞。

### 2. 中：问题中的 NUL 可使已进入业务的请求完全丢失审计

- **证据：`app/service.py:45`** 只校验长度，接受 JSON `{"question":"q\u0000hide"}`；**`app/service.py:89`、`app/service.py:95`、`app/service.py:105`、`app/service.py:111`** 在成功和失败路径均原样保存问题；**`app/audit_store.py:72`、`app/audit_store.py:88`** 将其作为 PostgreSQL 文本写入。NUL 无法存入该文本字段，写入失败；显式 `commit()`（`:62`）不能解决输入不可存储的问题。
- 复现：有效凭据提交上述问题，编排分别模拟成功和 OrchestrationError；两次均返回 **500**，独立连接按固定 request_id 查询均不存在记录。可以让本次已执行/已失败的业务没有审计，不能删除以前的记录。
- **红测试**：`PersistenceAdversarialTest.test_nul_question_is_rejected_or_audited_on_success_and_failure`，两种路径均失败；安全预期是业务前 422，或完整保留审计。
- **建议**：请求模型在业务执行前拒绝 NUL，并覆盖非法 Unicode 的可存储性；审计序列化对不可信文本采用明确的转义策略，避免错误描述或事件载荷再次破坏审计。给审计持久化失败增加可靠告警/补偿渠道。

### 3. 低：非 ASCII Bearer 触发未处理异常，401 变成 500

- **证据：`app/identity.py:110`、`app/identity.py:112`** 将任意字符串交给 `hmac.compare_digest`，非 ASCII 字符串会抛 TypeError；**`app/main.py:113`** 只捕获 IdentityError。
- 复现：原始头字节 `Authorization: Bearer \xff`，ASGI 层两个端点均返回 **500**。未得到身份或轨迹，属于畸形凭据错误处理缺陷，不是提权；未对真实反向代理进行复现。
- **红测试**：`IdentityAdversarialTest.test_non_ascii_bearer_is_401_on_both_routes`，两个端点预期 401、实际 500。
- **建议**：明确校验 Bearer token 字符集，非法凭据统一转 IdentityError/401；配置侧也拒绝不符合格式的 token。

## 未发现绕过的检查

- `resolve(authorization, table)` 签名及额外身份参数拒绝：绿（`app/identity.py:95`）。
- 请求体 `groups / principal_tags / acl`，包括数组、对象、null：全部 422，业务函数未调用（`app/service.py:43`）。查询参数与伪造身份头也不能覆盖凭据标签。
- 缺失、错误、拼接 Bearer 对两个端点均 401；不同标签读轨迹仍 403，伪造标签无效（`app/main.py:109`、`:155`、`:183`、`:206`）。
- `record()` 显式 commit 修复有效：隐式只读事务 → record → rollback → close → 独立连接读回，run 与事件均存在（`app/audit_store.py:62`、`:71`；调用方回滚见 `app/main.py:171`）。数据库读事务已失败时仍能落 error 审计；事件序列化失败不会留下半条 run。这些测试均绿。

## 复跑

先从仓库创建新的临时冻结副本，将新增测试复制进去；不要直接在 live 工作区运行而误测未提交代码。以下假设已经进入冻结副本，`EKA_TEST_DATABASE_URL` 指向可写的独立测试库：

```bash
export EKA_TEST_DATABASE_URL=postgresql://eka:eka@127.0.0.1:5432/eka_identity_review_20261113
/Users/sunqi/projects/enterprise-knowledge-assistant/.venv/bin/python -m unittest tests.test_identity tests.test_api tests.test_service_db -v
/Users/sunqi/projects/enterprise-knowledge-assistant/.venv/bin/python -m unittest tests.test_service_identity_adversarial -v
```

基线应返回 0；当前冻结版本对抗测试应返回 1，显示上述 5 个失败断言。冻结副本保留 `baseline.log` 和 `adversarial.log`；独立测试库保留供复核。

## 修复闭环（后续授权实施，2026-11-13）

上述发现保留为冻结提交的历史结论。后续在 `8641a5c` 基础上实施修复，保留 live 原有改动：

- 新增审计 `credential_id`，复用完整凭据 SHA-256 指纹；成功、失败问答均记录归属，轨迹只允许同一凭据读取，响应不输出指纹。`ensure_schema` 幂等添加列；旧记录保持 NULL 并返回 403，不按组或短名称回填。凭据轮换后新凭据不能读取旧凭据轨迹。
- 请求模型在业务前拒绝 NUL（422）；非 ASCII Bearer 转为 IdentityError（401），配置侧也拒绝非 ASCII token。
- 11 条对抗测试转为永久回归，安全预期不变；仅真实落库的所有者测试夹具补充新归属列。另补成功/失败 HTTP 问答到轨迹查询的真实数据库链路测试，确保归属由服务自动写入。
- 独立副本验证最终合并代码：**58/58 全绿，0 跳过**，其中原对抗测试 **11/11**。包含名称前缀碰撞、旧记录拒绝、标签变化及指纹不外泄检查。共用身份及 schema 的任务模块另跑 **8/8 全绿**。
- `bash scripts/check_service_identity.sh` 要求显式设置独立测试库，缺失即失败；`.github/workflows/service-identity.yml` 在每次 push/PR 使用 pgvector PostgreSQL 跑该脚本。工作流已添加，尚未推送到远端执行；未设置远端分支保护。

原始红测试副本与日志仍保留在 `/private/tmp/service-identity-7adadfc-review`。当前测试夹具已适配新增字段，重现历史红结果请使用原冻结评审副本。
