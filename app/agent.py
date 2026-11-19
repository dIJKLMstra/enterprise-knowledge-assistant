"""Agent CLI：默认固定检索与回答，--loop 启用模型自主检索。

用法：
    python -m app.agent "员工年假怎么计算" --groups public,hr
    python -m app.agent "员工年假怎么计算" --groups public,hr --trace
    python -m app.agent "项目延期原因" --groups public --loop

所有模式共用工具护栏、答案渲染和退出码。
"""

from __future__ import annotations

import argparse
import json
import sys

from .acl import parse_principal
from .cli_output import exit_code, render
from .config import Settings, default_model_for
from .db import connect
from .embedding import build_embedder
from .generate import DeepSeekGenerator, GenerationError
from .knowledge_loop import run_knowledge_loop, print_loop_step
from .orchestrator import OrchestrationError, run_fixed_sequence
from .retrieve import describe
from .tools import AuditEvent, ToolContext


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="检索与带引用回答；--loop 启用模型自主检索")
    parser.add_argument("question", nargs="+", help="自然语言问题")
    parser.add_argument(
        "--top-k",
        type=int,
        help="检索块数（1..20），覆盖 RETRIEVE_TOP_K；超过 20 工具层会拒绝",
    )
    parser.add_argument(
        "--min-score",
        type=float,
        default=0.0,
        help="相似度下限，低于此值视为无命中（默认 0.0；传 -1 关闭过滤）",
    )
    parser.add_argument("--provider", help="覆盖 EMBEDDING_PROVIDER（默认读配置）")
    parser.add_argument("--model", help="覆盖 EMBEDDING_MODEL")
    parser.add_argument(
        "--extractive",
        action="store_true",
        help="不调用生成模型，只摘原文（无 key 或只想验证链路时用）",
    )
    parser.add_argument(
        "--groups",
        help=(
            "以哪些组的身份检索（逗号分隔），例如 --groups public,hr。"
            "不传时只有 public；传空串则什么都看不到。"
        ),
    )
    parser.add_argument(
        "--trace",
        action="store_true",
        help="以 JSON 打印完整轨迹（默认打印每步摘要）",
    )
    parser.add_argument("--loop", action="store_true", help="让模型根据每轮结果自主选择下一步检索或回答")
    parser.add_argument("--show-chunks", action="store_true", help="打印检索命中的完整原文片段")
    parser.add_argument("--fallback-extractive", action="store_true",
                        help="固定模式下，生成调用失败时显式退回原文摘录并记录兜底原因")
    return parser


def _fail(message: str) -> int:
    print(f"错误: {message}", file=sys.stderr)
    return 2


def render_trace(events: tuple[AuditEvent, ...], *, as_json: bool = False) -> None:
    """打印轨迹。JSON 形态用于落盘/贴工单，摘要形态用于人工快速核对。"""
    print("\n轨迹（" + " → ".join(e.tool for e in events) + "）:")
    if as_json:
        print(
            json.dumps(
                [event.to_dict() for event in events], ensure_ascii=False, indent=2
            )
        )
        return
    for event in events:
        print(
            f"  [{event.call_index}] {event.tool:<22} {event.decision:<12}"
            f" {event.elapsed_ms:8.1f}ms  {event.reason}"
        )
        summary = event.summary
        if summary.get("fallback_reason"):
            print(f"      已退回原文摘录: {summary['fallback_reason']}")
        if event.tool == "search_documents" and "result_count" in summary:
            print(
                f"      结果 {summary['result_count']} 块  chunk_ids="
                f"{summary.get('chunk_ids')}  acl={summary.get('acl_filter')}"
                f"/{summary.get('acl_postcheck')}"
            )
        if event.tool == "answer_with_citations" and "citation_map" in summary:
            print(
                f"      引用映射 {summary['citation_map']}  refused="
                f"{summary.get('refused')}  unsupported={summary.get('unsupported')}"
            )


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.loop and (args.extractive or args.fallback_extractive):
        return _fail("--loop 不能与 --extractive 或 --fallback-extractive 同用")
    question = " ".join(args.question).strip()
    if not question:
        return _fail("问题不能为空")

    try:
        settings = Settings.from_env()
    except ValueError as exc:
        return _fail(f"配置无效: {exc}")

    provider = (args.provider or settings.embedding_provider).strip()
    if args.model:
        model = args.model
    elif provider.lower() == settings.embedding_provider:
        model = settings.embedding_model
    else:
        model = default_model_for(provider)

    try:
        embedder = build_embedder(
            provider,
            model=model,
            dim=settings.embedding_dim,
            api_key=settings.openai_api_key,
            base_url=settings.openai_base_url,
            batch_size=settings.embedding_batch_size,
            max_seq_length=settings.embedding_max_seq_length,
            device=settings.embedding_device,
        )
    except Exception as exc:  # noqa: BLE001 - CLI 边界
        return _fail(f"初始化 embedding 失败: {exc}")

    generator = None
    if not args.extractive:
        try:
            generator = DeepSeekGenerator(
                api_key=settings.deepseek_api_key or "",
                model=settings.deepseek_model,
                base_url=settings.deepseek_base_url,
            )
        except GenerationError as exc:
            print(f"提示: {exc}，退到抽取式回答（--extractive 同效）", file=sys.stderr)

    if args.loop and generator is None:
        return _fail("--loop 需要有效的 DEEPSEEK_API_KEY，且不能使用 --extractive")

    top_k = args.top_k if args.top_k is not None else settings.top_k
    principal_tags = parse_principal(args.groups)
    try:
        conn = connect(settings.database_url)
    except Exception as exc:  # noqa: BLE001
        return _fail(
            f"连接数据库失败: {exc}（检查 docker compose up -d 与 DATABASE_URL）"
        )

    try:
        ctx = ToolContext(
            conn=conn,
            embedder=embedder,
            principal_tags=principal_tags,
            generator=generator,
            min_score=args.min_score,
            fallback_extractive=args.fallback_extractive,
        )
        print(
            f"embedding: {embedder.name} (dim={embedder.dim})  top_k={top_k}  "
            f"身份: {list(principal_tags) or '（无）'}"
        )
        try:
            if args.loop:
                result = run_knowledge_loop(ctx, question, top_k=top_k, on_step=print_loop_step)
            else:
                result = run_fixed_sequence(ctx, question, top_k=top_k)
        except OrchestrationError as exc:
            print(f"编排出错: {exc}", file=sys.stderr)
            render_trace(exc.events, as_json=args.trace)
            return 2
        conn.rollback()
    finally:
        conn.close()

    print(f"检索命中 {len(result.chunks)} 块:")
    print(describe(list(result.chunks)))
    if args.show_chunks:
        for rank, item in enumerate(result.chunks, start=1):
            print(f"\n----- [{rank}] {item.label} -----")
            print(item.content)
    render(question, result.answer)
    if result.usage is not None:
        print(f"本次总用量（规划 + 回答）: {result.usage.total_tokens} tokens")
    render_trace(result.events, as_json=args.trace)
    return exit_code(result.answer)


if __name__ == "__main__":
    raise SystemExit(main())
