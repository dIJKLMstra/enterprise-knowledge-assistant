"""端到端问答 CLI：一条 query → 检索 → 带引用生成。

用法：
    python -m app.ask "员工年假怎么计算"
    python -m app.ask "住宿报销标准" --top-k 3 --show-chunks
"""

from __future__ import annotations

import argparse
import sys

from .acl import parse_principal
from .config import Settings, default_model_for
from .db import connect
from .embedding import build_embedder
from .generate import (
    Answer,
    DeepSeekGenerator,
    GenerationError,
    answer_extractively,
    answer_with_llm,
    format_citations,
)
from .retrieve import RetrievalError, describe, retrieve


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="检索 + 带引用回答")
    parser.add_argument("question", nargs="+", help="自然语言问题")
    parser.add_argument("--top-k", type=int, help="检索块数，覆盖 RETRIEVE_TOP_K")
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
        help="不调用生成模型，只摘原文（无 key 或只想验证检索时用）",
    )
    parser.add_argument(
        "--groups",
        help=(
            "以哪些组的身份检索（逗号分隔），例如 --groups public,hr。"
            "不传时只有 public；传空串则什么都看不到。"
        ),
    )
    parser.add_argument(
        "--show-chunks", action="store_true", help="打印检索命中的原文片段"
    )
    return parser


def _fail(message: str) -> int:
    print(f"错误: {message}", file=sys.stderr)
    return 2


def exit_code(answer: Answer) -> int:
    """进程退出码：只有「给了结论却没依据」算失败。

    如实拒答（refused）说明护栏生效，不是错误；抽取式回答没有生成，也不算失败。
    """
    return 1 if answer.unsupported else 0


def render(question: str, answer: Answer) -> None:
    print("\n" + "=" * 72)
    print(f"问题: {question}")
    print("-" * 72)
    print(answer.text)
    print("-" * 72)
    print(format_citations(answer))
    if answer.invalid_refs:
        print(f"  警告: 模型引用了不存在的编号 {answer.invalid_refs}，已剔除")
    if answer.unsupported:
        print("  警告: 有结论但没有任何合法引用，可信度低，请人工核对")
    if answer.refused:
        print("  结果: 材料不足，已如实拒答（未编造）")
    meta = f"  模型: {answer.model}"
    if answer.prompt_tokens or answer.completion_tokens:
        meta += f" | tokens: prompt={answer.prompt_tokens} completion={answer.completion_tokens}"
    if not answer.generated:
        meta += " | 未生成"
    print(meta)
    print("=" * 72)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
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

    top_k = args.top_k if args.top_k is not None else settings.top_k
    principal_tags = parse_principal(args.groups)
    try:
        conn = connect(settings.database_url)
    except Exception as exc:  # noqa: BLE001
        return _fail(
            f"连接数据库失败: {exc}（检查 docker compose up -d 与 DATABASE_URL）"
        )

    try:
        print(
            f"embedding: {embedder.name} (dim={embedder.dim})  top_k={top_k}  "
            f"身份: {list(principal_tags) or '（无）'}"
        )
        try:
            results = retrieve(
                conn,
                embedder,
                question,
                top_k=top_k,
                min_score=args.min_score,
                principal_tags=principal_tags,
            )
        except RetrievalError as exc:
            return _fail(str(exc))
        print(f"检索命中 {len(results)} 块:")
        print(describe(results))
        if args.show_chunks:
            for rank, item in enumerate(results, start=1):
                print(f"\n----- [{rank}] {item.label} -----")
                print(item.content)

        if generator is None or not results:
            answer = answer_extractively(results)
        else:
            try:
                answer = answer_with_llm(question, results, generator)
            except GenerationError as exc:
                print(f"生成失败: {exc}", file=sys.stderr)
                print("退到抽取式回答", file=sys.stderr)
                answer = answer_extractively(results)
        conn.rollback()
    finally:
        conn.close()

    render(question, answer)
    return exit_code(answer)


if __name__ == "__main__":
    raise SystemExit(main())
