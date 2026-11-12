#!/bin/sh
# 容器启动：等库 → 确保语料已入库 → 交给 CMD。
#
# 为什么要先 ingest：没有语料的服务能起来，但每个问题都会答「现有资料未覆盖」，
# 看起来像模型坏了。宁可启动慢几秒，也不要一个「能跑但没用」的演示。
#
# ingest 是幂等的：内容与向量签名都没变的文档会跳过（几秒），改过的才重嵌。
# 想跳过这一步（比如只调 API 层）就设 EKA_SKIP_INGEST=1。

set -e

DB_URL="${DATABASE_URL:-postgresql://eka:eka@db:5432/eka}"

echo "[entrypoint] 等待数据库..."
# 用 python 探而不是 pg_isready：镜像里没装 postgresql-client
i=0
until python - "$DB_URL" <<'PY'
import sys, psycopg
try:
    psycopg.connect(sys.argv[1], connect_timeout=3).close()
except Exception:
    raise SystemExit(1)
PY
do
  i=$((i + 1))
  if [ "$i" -ge 60 ]; then
    echo "[entrypoint] 数据库 60 秒内未就绪，退出（检查 compose 里 db 服务与 DATABASE_URL）" >&2
    exit 1
  fi
  sleep 2
done
echo "[entrypoint] 数据库就绪"

if [ "${EKA_SKIP_INGEST:-0}" != "1" ]; then
  echo "[entrypoint] 导入语料（幂等，未变化的会跳过）..."
  python -m app.ingest data/samples
else
  echo "[entrypoint] EKA_SKIP_INGEST=1，跳过导入"
fi

if [ -z "${EKA_PRINCIPALS:-}" ]; then
  echo "[entrypoint] 警告：EKA_PRINCIPALS 未设置，所有 /v1/ask 将返回 401" >&2
fi

echo "[entrypoint] 启动服务"
exec "$@"
