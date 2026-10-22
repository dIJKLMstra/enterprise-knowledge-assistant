#!/bin/bash
# 幽灵内容清理验证：临时文件入库 → 清空 → 删除 → prune
set -u
cd "$(dirname "$0")/.."
PY=.venv/bin/python
GHOST=data/samples/zz-ghost-test.md

printf '# 临时文档\n\n这段内容只用于验证清理逻辑。\n' > "$GHOST"
echo "--- 1. 首次入库 ---"
$PY -B -m app.ingest data/samples --provider fake 2>&1 | grep -E 'zz-ghost|完成'

: > "$GHOST"
echo "--- 2. 文件被清空后重新导入 ---"
$PY -B -m app.ingest data/samples --provider fake 2>&1 | grep -E 'zz-ghost|完成'

printf '# 临时文档\n\n再次写入内容。\n' > "$GHOST"
$PY -B -m app.ingest data/samples --provider fake >/dev/null 2>&1
rm -f "$GHOST"
echo "--- 3. 文件被删除后 --prune ---"
$PY -B -m app.ingest data/samples --provider fake --prune 2>&1 | grep -E 'zz-ghost|完成'

echo "--- 4. 最终库状态 ---"
$PY -B -m scripts.check_db
