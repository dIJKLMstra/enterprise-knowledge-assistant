# 演示级镜像：单进程 uvicorn + 本地 bge-m3。
#
# 两个刻意的取舍：
#
# 1. **模型不烤进镜像**。bge-m3 约 2GB，烤进去镜像会到 5GB 以上，每次改动都要重传。
#    改为运行时挂载 HF 缓存卷（compose 里已配），首次启动从镜像源下载一次。
#    代价：第一次启动慢且需要网络。演示环境提前 `docker compose run --rm api
#    python -c "from sentence_transformers import SentenceTransformer as S; S('BAAI/bge-m3')"`
#    预热一次即可。
#
# 2. **单进程、无 gunicorn**。演示流量一人到十人，多 worker 只会让每个 worker
#    各加载一份 2GB 模型。要扩就得上独立推理服务，不是加 `--workers`。

FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    HF_HOME=/models/hf \
    HF_ENDPOINT=https://hf-mirror.com

# torch 的 CPU wheel 需要 libgomp；psycopg[binary] 自带 libpq，不用装 postgresql-client
RUN apt-get update \
 && apt-get install -y --no-install-recommends libgomp1 curl \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# 先装依赖再拷代码：改代码不会让 torch 那一层缓存失效
COPY requirements.txt requirements-local.txt ./
RUN pip install --upgrade pip && pip install -r requirements-local.txt

COPY app ./app
COPY scripts ./scripts
COPY sql ./sql
COPY data ./data
COPY docker/entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

# 非 root 运行；HF_HOME 目录要可写
RUN useradd -m -u 10001 eka && mkdir -p /models/hf && chown -R eka:eka /models /app
USER eka

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=180s --retries=3 \
  CMD curl -fsS http://127.0.0.1:8000/health || exit 1

ENTRYPOINT ["/entrypoint.sh"]
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
