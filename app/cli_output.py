"""Shared answer rendering and CLI exit semantics."""
from __future__ import annotations

from .generate import Answer, format_citations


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

