# 服务化 Demo（W4 遗留项）· 2026-11-12

状态：**可演示的服务，不是生产级**。这是本文件反复强调的一句话，下面每节都会说明
它在哪里不达标。

## 一、这一块补了什么

| 项 | 之前 | 现在 |
| --- | --- | --- |
| 交互方式 | `app.ask` / `app.agent` 命令行 | `POST /v1/ask` HTTP |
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
POST /v1/ask              问答，需要 Bearer 凭据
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
2. **没有连接池**。每请求 `connect()` 一次，psycopg 的 `Connection` 不是线程安全，
   跨线程共享会出难复现的错误。演示流量够用，并发上百要上 pool。
3. **单进程 uvicorn**。多 worker 只会让每个 worker 各加载一份 2GB 模型。要扩得拆出
   独立推理服务。
4. **轨迹可见性只到「组」这一级**。同组同事互见轨迹。真实系统应按 user id 收窄，
   而本项目没有 user 概念。
5. **没有限流、没有超时中断**。一个 30 秒的生成请求会占住一个线程。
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

新增 41 条，总数 276 → 317：

变异验证从 28 条扩到 **30 条**（新增服务层身份 2 条），30/30 全检出：

| 变异 | 破坏什么 | 红了几条 |
| --- | --- | --- |
| `identity-empty-table-open` | 空凭据表放行所有人（fail-open） | 1 |
| `identity-scheme-unchecked` | 不校验 `Bearer` 前缀 | 1 |

探针同时加了 `tests.test_identity` —— 不加的话，这两条变异永远不会被发现。

⚠️ **简历上的「28/28 种代码变异」需要改成「30/30」**，否则与仓库对不上。

具体新增测试：

- `tests/test_identity.py`（18 条）—— 配置解析、凭据形态、
  `resolve()` 签名里没有业务参数（内省断言）
- `tests/test_api.py`（16 条）—— 401 / 422 / 403 / 404 / 200 契约、请求体白名单四条
- `tests/test_service_db.py`（7 条，需库）—— 落库回环、正文默认不存、
  失败也留痕、**挺过调用方 rollback**

## 八、下一步

按定下的顺序，下一块是 **Agent 循环 + 差旅报销场景**。这块的服务骨架已经就位：

- `POST /v1/ask` 是单轮问答；循环需要新增 `POST /v1/tasks`（异步，返 task_id）；
- 轨迹表已经能存多次工具调用，循环的每一步天然落成一条 `audit_events`；
- 但**多步循环不该跑在一个 HTTP 请求里**（报销流程含人工确认，可能几分钟到几小时），
  需要任务状态机 + 轮询接口。这部分在 Agent 循环那块设计。
