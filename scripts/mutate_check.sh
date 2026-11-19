#!/bin/bash
# 变异验证：逐处破坏护栏，确认 scripts/audit_permissions.py 会变红。
#
# 目的只有一个 —— 证明那 14 条对抗用例不是空转。工作区代码不会被修改：
# 每次变异都发生在 mktemp -d 的副本里。
#
#   EKA_TEST_DATABASE_URL=postgresql://eka:eka@127.0.0.1:5432/eka \
#     ./scripts/mutate_check.sh
#
# 判定要求（缺一不可，否则「环境坏了」也会被误判成「变异被检出」）：
#
#   baseline   未变异的代码必须先 14/14 绿、红 0，否则直接 exit 2
#   红        只统计以 `FAIL:` 开头的断言失败行；ERROR（环境/连接问题）不算红
#   errors    连接类错误判为「实验无效」；变异自身导致的代码崩溃算检出
#
# 用临时库做一次真停库验证：
#   EKA_TEST_DATABASE_URL=postgresql://...:5999/x ./scripts/mutate_check.sh   # -> exit 2

set -uo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PY="$ROOT/.venv/bin/python"
: "${EKA_TEST_DATABASE_URL:?必须设置 EKA_TEST_DATABASE_URL（缺库时用例会被跳过）}"
export EKA_TEST_DATABASE_URL

WORK="$(mktemp -d)" || { echo "无法创建临时目录，中止。" >&2; exit 2; }
[ -d "$WORK" ] || { echo "mktemp 返回的不是目录: ${WORK}，中止。" >&2; exit 2; }
trap 'rm -rf "$WORK"' EXIT

fail=0
# 变异总数由脚本自身数出来：硬编码会在每次新增变异时漂移（已经漏过一次）。
TOTAL_MUTATIONS=$(grep -c '^try ' "$0")

# 跑一次 audit，回填 CODE / ERRORS / RECORDS / CASES
probe() {
  local dir="$1"
  local out_a out_u code_a code_u
  out_a="$(cd "$dir" && PYTHONPATH="$dir" "$PY" -m scripts.audit_permissions 2>&1)"
  code_a=$?
  out_u="$(cd "$dir" && PYTHONPATH="$dir" "$PY" -m unittest \
    tests.test_acl tests.test_tools tests.test_orchestrator tests.test_agent \
    tests.test_cli_output tests.test_identity 2>&1)"
  code_u=$?

  local combined
  combined="$(printf '%s\n%s\n' "$out_a" "$out_u")"

  if [ "$code_a" -ne 0 ] || [ "$code_u" -ne 0 ]; then
    CODE=1
  else
    CODE=0
  fi

  local audit_cases unit_records
  audit_cases="$(printf '%s\n' "$out_a" | sed -n 's/.*失败用例 \([0-9][0-9]*\) .*/\1/p' | tail -1)"
  audit_cases="${audit_cases:-0}"
  unit_records="$(printf '%s\n' "$out_u" | grep -cE '^(FAIL|ERROR):')"
  unit_records="${unit_records:-0}"

  RECORDS="$(printf '%s\n' "$out_a" | sed -n 's/.*失败记录 \([0-9][0-9]*\) .*/\1/p' | tail -1)"
  RECORDS="${RECORDS:-0}"
  ERRORS="$(printf '%s\n' "$combined" | sed -n 's/.*errors=\([0-9][0-9]*\).*/\1/p' | tail -1)"
  ERRORS="${ERRORS:-0}"

  AUDIT_CASES=$audit_cases
  UNIT_CASES=$unit_records
  CASES=$((audit_cases + unit_records))

  if printf '%s\n' "$combined" | grep -qiE 'psycopg|could not connect|connection refused|operation not permitted|could not receive data|connection to server'; then
    ENVERR=1
  else
    ENVERR=0
  fi
}

# ---------- baseline ----------
BASE="$WORK/baseline"
mkdir -p "$BASE" || { echo "无法创建 baseline 目录，中止。" >&2; exit 2; }
cp -R "$ROOT/app" "$ROOT/scripts" "$ROOT/sql" "$ROOT/tests" "$BASE"/ \
  || { echo "复制工作区到临时目录失败，中止。" >&2; exit 2; }

echo "变异验证（每次都在临时副本里进行，工作区不变）"
echo
echo "baseline 未变异代码"
probe "$BASE"
if [ "$CODE" -ne 0 ] || [ "$CASES" -ne 0 ] || [ "$RECORDS" -ne 0 ]; then
  echo "  baseline 不绿（exit=$CODE audit $AUDIT_CASES 条 / 单测 $UNIT_CASES 条）" >&2
  echo "  基线不通过时，任何变异的「变红」都无法归因，中止。" >&2
  exit 2
fi
echo "  exit=0  audit 失败 0 条  单测失败 0 条 ✓"
rm -rf "$BASE"
echo

# $1=标签 $2=文件 $3=原文 $4=替换成 $5=预期最少失败用例数
try() {
  local label="$1" file="$2" old="$3" new="$4" expect="$5"
  local dir="$WORK/$label"
  mkdir -p "$dir" || { echo "  $label  无法创建目录"; fail=1; return; }
  cp -R "$ROOT/app" "$ROOT/scripts" "$ROOT/sql" "$ROOT/tests" "$dir"/ || {
    echo "  $label  复制失败"; fail=1; rm -rf "$dir"; return; }

  "$PY" - "$dir/$file" "$old" "$new" <<'PY'
import pathlib, sys
p = pathlib.Path(sys.argv[1])
s = p.read_text(encoding="utf-8")
assert sys.argv[2] in s, f"锚点不存在，脚本需要更新: {sys.argv[2][:60]!r}"
p.write_text(s.replace(sys.argv[2], sys.argv[3], 1), encoding="utf-8")
PY
  if [ $? -ne 0 ]; then
    echo "  $label  锚点失效（源码已变，需要更新变异定义）"
    fail=1
    rm -rf "$dir"
    return
  fi

  probe "$dir"

  local hit=$CASES
  if [ "$ENVERR" -eq 1 ]; then
    echo "  $label  连不上库 —— 这次实验无效，不是变异生效 ✗"
    fail=1
  elif [ "$CODE" -eq 0 ]; then
    echo "  $label  未被检出 ✗ （护栏被破坏但仍然全绿）"
    fail=1
  elif [ "$hit" -lt "$expect" ]; then
    echo "  $label  只红 $hit 条用例（audit $AUDIT_CASES + 单测 ${UNIT_CASES}），少于预期 $expect ✗"
    fail=1
  else
    echo "  $label  红 $hit 条用例（audit $AUDIT_CASES + 单测 ${UNIT_CASES}）✓ （exit=${CODE}）"
  fi
  rm -rf "$dir"
}

# 空字符串退回 public —— 这是 --groups "" 和 `acl:` 空的真实 fail-open 形态。
# （只改 `None` 分支不会被检出：None 代表「没传」，给 public 本来就是设计行为。）
try empty-tags-default-to-public \
  app/acl.py \
  '    seen: set[str] = set()
    result: list[str] = []' \
  '    if not any(str(p).strip() for p in parts):
        return ("public",)
    seen: set[str] = set()
    result: list[str] = []' \
  5

# 去掉 SQL 的权限过滤：直接打生产检索路径，只有 sql 层用例能抓到
try acl-sql \
  app/retrieve.py \
  "WHERE d.acl_tags && %s::text[]" \
  "WHERE %s::text[] IS NOT NULL" \
  3

try citation-upper-bound \
  app/generate.py \
  "valid = {rank for rank in indexes if 1 <= rank <= len(results)}" \
  "valid = {rank for rank in indexes if rank >= 0}" \
  2

try refusal-anywhere \
  app/generate.py \
  '    head = text.strip()[:60]
    return head.startswith(REFUSAL_PREFIX) or REFUSAL_PREFIX in head' \
  '    return REFUSAL_PREFIX in text' \
  1

try frontmatter-into-chunks \
  app/ingest.py \
  '    meta_block, text = parse_frontmatter(raw_text)' \
  '    meta_block, text = parse_frontmatter(raw_text)
    text = raw_text' \
  1

# ---- W3 工具层（ADR 0004）----

# 工具层不再复核 ACL：模拟检索层回归，看第二道防线是否真的在守
try tool-acl-postcheck \
  app/tools.py \
  '        leaked = [
            item
            for item in results
            if not (set(item.acl_tags) & set(self._ctx.principal_tags))
        ]' \
  '        leaked = []' \
  1

# 参数白名单失效：模型可以在参数里塞 groups
try tool-param-whitelist \
  app/tools.py \
  'unknown = sorted(map(str, set(raw_args) - allowed))' \
  'unknown = []' \
  3

# 引用封闭失效：可以引用未检索到的 chunk
try tool-citation-closure \
  app/tools.py \
  'outside = [i for i in deduped if i not in available]' \
  'outside = []' \
  3

# 审计栏变成回声（不再反映实际返回内容）
try tool-acl-tags-echo \
  app/tools.py \
  '"acl_tags_seen": sorted({tag for item in results for tag in item.acl_tags}),' \
  '"acl_tags_seen": sorted(self._ctx.principal_tags),' \
  1

# 审计摘要变成常量：只断言长度的话这条活不下来
try tool-answer-digest-const \
  app/tools.py \
  '"answer_sha256": hashlib.sha256(answer.text.encode("utf-8")).hexdigest(),' \
  '"answer_sha256": "0" * 64,' \
  1

# chunk_ids 长度上限失效：模型可以传 2 万条
try tool-chunk-ids-cap \
  app/tools.py \
  'if len(chunk_ids) > MAX_CHUNK_IDS:' \
  'if False:' \
  1

# 审计值不截断：模型能用超长 query 把日志撑爆
try tool-audit-trim-value \
  app/tools.py \
  '    if len(text) <= MAX_AUDIT_STR:
        return text' \
  '    if True:
        return text' \
  1

# 审计键不截断：单个超长 key 能把一条记录撑到上限的 25 倍
try tool-audit-trim-key \
  app/tools.py \
  '            _clip(str(key)): _trim_for_audit(item, depth=depth + 1)' \
  '            str(key): _trim_for_audit(item, depth=depth + 1)' \
  1

# tool / reason 不截断
try tool-audit-trim-tool \
  app/tools.py \
  '                    tool=_clip(str(tool)),' \
  '                    tool=str(tool),' \
  1

# 截断标记可被伪造
try tool-audit-marker-forgeable \
  app/tools.py \
  'AUDIT_MARKER = "\x00truncated"' \
  'AUDIT_MARKER = "truncated"' \
  1

# min_score 写死：只有用非默认值才能检出
try tool-min-score-passthrough \
  app/tools.py \
  'min_score=self._ctx.min_score,' \
  'min_score=0.0,' \
  1

# 空身份时跳过 ACL 复核（fail-closed 最关键的一格）
try tool-postcheck-empty-principal \
  app/tools.py \
  '        leaked = [
            item
            for item in results
            if not (set(item.acl_tags) & set(self._ctx.principal_tags))
        ]' \
  '        leaked = [] if not self._ctx.principal_tags else [
            item
            for item in results
            if not (set(item.acl_tags) & set(self._ctx.principal_tags))
        ]' \
  1

# 轨迹条目可被就地篡改（frozen 只挡字段赋值，不挡字段内 dict）
try tool-trace-deep-mutable \
  app/tools.py \
  'return tuple(copy.deepcopy(event) for event in self._events)' \
  'return tuple(self._events)' \
  1

# 参数白名单可被外部拓宽
try tool-specs-widenable \
  app/tools.py \
  '{"required": frozenset({"query"}), "optional": frozenset({"top_k"})}' \
  '{"required": {"query"}, "optional": {"top_k"}}' \
  1

# 未闭合 frontmatter 退回「当正文」—— fail-open 回归
try frontmatter-unclosed-open \
  app/acl.py \
  '    # 有开头没闭合：作者写了 acl: 却没关上，退回“当正文”会让它静默变成公开。' \
  '    return {}, text
    # 有开头没闭合：作者写了 acl: 却没关上，退回“当正文”会让它静默变成公开。' \
  2

# ---------- 编排层与 CLI ----------
# 前三块（ACL / 检索 / 工具）之外，编排与 CLI 是 W3 新增的两层。
# 它们各自的不变量都在注释里写着，但没有变异验证就是在赌注释没漂移。

# 固定序列被换序。ADR 0005 明确「没有 planner，顺序是模块常量」——
# 调换顺序会让第二步先跑，缺 chunk_ids 直接失败，但只有测试能说明这一点。
try orch-sequence-order \
  app/orchestrator.py \
  'FIXED_SEQUENCE: tuple[str, ...] = ("search_documents", "answer_with_citations")' \
  'FIXED_SEQUENCE: tuple[str, ...] = ("answer_with_citations", "search_documents")' \
  2

# 去掉 ctx 同一性校验：另传一个身份会被静默忽略，
# 调用方以「我传了 ctx」为由相信身份是自己给的 —— 静默越权。
try orch-ctx-identity-check \
  app/orchestrator.py \
  '    if runner is not None and runner.ctx is not ctx:' \
  '    if False and runner is not None and runner.ctx is not ctx:' \
  1

# 失败时不带轨迹：最需要审计的那次调用恰好没有记录。
try orch-error-drops-trace \
  app/orchestrator.py \
  '            f"{FIXED_SEQUENCE[0]} 失败: {exc}", events=tools.events' \
  '            f"{FIXED_SEQUENCE[0]} 失败: {exc}", events=()' \
  1

# 第二步参数不再来自第一步输出：引用窗口被掏空，
# 答案会退化成「无引用」的抽取式，而轨迹里两步都显示 ok。
try orch-second-step-ids \
  app/orchestrator.py \
  '    chunk_ids = [item.chunk_id for item in chunks]' \
  '    chunk_ids = []' \
  2

# 返回值的轨迹不是快照：改 result 能篡改 runner 的历史。
try orch-trace-not-snapshot \
  app/orchestrator.py \
  '        events=tools.events,' \
  '        events=tools._events,' \
  1

# 「有结论但无依据」退出码 0：幻觉被当成成功，CI 与告警全部失效。
try cli-unsupported-exit-zero \
  app/cli_output.py \
  '    return 1 if answer.unsupported else 0' \
  '    return 0' \
  2

# 编排失败退出码 0：脚本化调用无法区分「答了」和「炸了」。
try cli-orchestration-error-exit-zero \
  app/agent.py \
  '            return 2' \
  '            return 0' \
  1

# 连接不关：长跑 CLI 会耗尽连接池，且失败路径泄漏更隐蔽。
try cli-conn-close-skipped \
  app/agent.py \
  '    finally:
        conn.close()' \
  '    finally:
        pass' \
  1

# ---------- 服务层身份 ----------
# 这一层是「不再自报身份」的全部依据。它错的时候不会有任何报错，
# 只会安静地把不该看的数据给出去 —— 所以必须有变异证明测试不是空转。

# 空凭据表放行所有人：配置漏了会变成「无认证服务」，而不是「谁都进不来」
try identity-empty-table-open \
  app/identity.py \
  '    if not authorization:
        raise IdentityError("缺少 Authorization 头")' \
  '    if not table:
        return Principal(name="anonymous", tags=("public",))
    if not authorization:
        raise IdentityError("缺少 Authorization 头")' \
  1

# 不校验 scheme：Basic / 任意前缀都能冒充 Bearer
try identity-scheme-unchecked \
  app/identity.py \
  '    if scheme.lower() != "bearer" or not token.strip():' \
  '    if not token.strip():' \
  1

echo
if [ "$fail" -eq 0 ]; then
  echo "结论: ${TOTAL_MUTATIONS}/${TOTAL_MUTATIONS} 变异全部被检出（baseline 绿、无连接类错误）。"
  echo "分层: 工具层 14 + ACL/检索/生成 6 + 编排与 CLI 8 + 服务层身份 2。"
  echo "探针 = 14 条对抗用例 + test_acl/test_tools/test_orchestrator/test_agent/test_cli_output/test_identity。"
else
  echo "结论: 有变异未被检出、或锚点失效、或环境异常，需要修正。" >&2
fi
exit "$fail"
