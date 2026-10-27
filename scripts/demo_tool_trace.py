"""工具层轨迹演示：两个工具 + 一次越权尝试，打印完整 JSON 轨迹。

    .venv/bin/python -m scripts.demo_tool_trace
    .venv/bin/python -m scripts.demo_tool_trace --groups public,hr

需要已入库的样例文档（`python -m app.ingest data/samples`）。
"""

from __future__ import annotations

import argparse
import json
import sys

from app.acl import parse_principal
from app.config import Settings
from app.db import connect
from app.embedding import build_embedder
from app.generate import DeepSeekGenerator, GenerationError
from app.tools import InvalidToolArgs, PermissionDenied, ToolContext, ToolRunner


def _run(groups: str, question: str, *, with_llm: bool) -> None:
    settings = Settings.from_env()
    embedder = build_embedder(
        settings.embedding_provider,
        model=settings.embedding_model,
        dim=settings.embedding_dim,
        batch_size=settings.embedding_batch_size,
        max_seq_length=settings.embedding_max_seq_length,
        device=settings.embedding_device,
    )
    generator = None
    if with_llm:
        try:
            generator = DeepSeekGenerator(
                api_key=settings.deepseek_api_key or "",
                model=settings.deepseek_model,
                base_url=settings.deepseek_base_url,
            )
        except GenerationError as exc:
            print(f"（未启用生成模型：{exc}）\n", file=sys.stderr)

    conn = connect(settings.database_url)
    try:
        principal = parse_principal(groups)
        ctx = ToolContext(
            conn=conn, embedder=embedder, principal_tags=principal, generator=generator
        )
        runner = ToolRunner(ctx)
        print(f"身份 groups={list(principal) or '（无）'}   问题: {question}\n")

        try:
            hits = runner.call("search_documents", {"query": question, "top_k": 3})
            print(f"检索命中 {len(hits)} 块: {[h.label for h in hits]}")
            answer = runner.call(
                "answer_with_citations",
                {"question": question, "chunk_ids": [h.chunk_id for h in hits]},
            )
            print(f"回答（首行）: {answer.text.splitlines()[0][:70]}")
        except (PermissionDenied, InvalidToolArgs) as exc:
            print(f"拒绝: {exc}")

        # 第二次演示：换一个新 runner，模拟模型试图在参数里塞身份
        print("\n--- 越权尝试：模型在参数里塞 groups ---")
        runner2 = ToolRunner(ctx)
        try:
            runner2.call("search_documents", {"query": question, "groups": ["hr"]})
        except InvalidToolArgs as exc:
            print(f"拒绝: {exc}")
        for event in json.loads(runner2.trace_json()):
            print(f"  decision={event['decision']}")
            print(f"  reason={event['reason']}")
            print(f"  model_args（原样留底）={event['model_args']}")
            print(f"  实际身份={event['principal_tags']}")

        print("\n--- 完整轨迹 JSON ---")
        print(json.dumps(json.loads(runner.trace_json()), ensure_ascii=False, indent=2))
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="打印工具调用轨迹")
    parser.add_argument("question", nargs="?", default="员工年假有多少天，未休完怎么结转")
    parser.add_argument("--groups", default=None, help="身份标签，逗号分隔；不传只有 public")
    parser.add_argument("--llm", action="store_true", help="调用生成模型（需 DEEPSEEK_API_KEY）")
    args = parser.parse_args(argv)
    _run(args.groups, " ".join([args.question]).strip(), with_llm=args.llm)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
