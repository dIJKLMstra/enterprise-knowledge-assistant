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

# 跑一次 audit，回填 CODE / ERRORS / RECORDS / CASES
probe() {
  local dir="$1" out
  out="$(cd "$dir" && PYTHONPATH="$dir" "$PY" -m scripts.audit_permissions 2>&1)"
  CODE=$?
  ERRORS="$(printf '%s\n' "$out" | sed -n 's/.*errors=\([0-9][0-9]*\).*/\1/p' | tail -1)"
  ERRORS="${ERRORS:-0}"
  RECORDS="$(printf '%s\n' "$out" | sed -n 's/.*失败记录 \([0-9][0-9]*\) .*/\1/p' | tail -1)"
  RECORDS="${RECORDS:-0}"
  CASES="$(printf '%s\n' "$out" | sed -n 's/.*失败用例 \([0-9][0-9]*\) .*/\1/p' | tail -1)"
  CASES="${CASES:-0}"
  # 区分「环境连不上库」和「变异导致代码崩溃」：两者都会产生 ERROR，
  # 但前者说明这次实验无效，后者恰恰是护栏生效的证据。
  if printf '%s\n' "$out" | grep -qiE 'psycopg|could not connect|connection refused|operation not permitted|could not receive data|connection to server'; then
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
  echo "  baseline 不绿（exit=$CODE 失败用例=$CASES 失败记录=${RECORDS}）" >&2
  echo "  基线不通过时，任何变异的「变红」都无法归因，中止。" >&2
  exit 2
fi
echo "  exit=0 失败用例=0 失败记录=0 ✓"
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
    echo "  $label  只红 $hit 条用例（失败记录 ${RECORDS}），少于预期 $expect ✗"
    fail=1
  else
    echo "  $label  红 $hit 条用例（失败记录 ${RECORDS}）✓ （exit=${CODE}）"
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

echo
if [ "$fail" -eq 0 ]; then
  echo "结论: 5/5 变异全部被检出（baseline 绿、无连接类错误），14 条对抗用例确实在守着对应路径。"
else
  echo "结论: 有变异未被检出、或锚点失效、或环境异常，需要修正。" >&2
fi
exit "$fail"
