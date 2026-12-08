"""文本切分。

按字符数控制块大小（中文场景比 token 更直观），块边界优先吸附到句子/行尾，
块之间保留可配置的字符重叠，避免一句话被切断后语义丢失。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Passage:
    text: str
    location: str | None = None
    page_number: int | None = None


# 切分算法版本。算法行为变化时递增，让 ingest 知道旧块需要重切。
# 1: 句子装箱 + 原子片段回退（overlap 可能退化为 0，块数可能爆炸）
# 2: 字符窗口 + 句子边界吸附，overlap 精确生效
CHUNKER_VERSION = 2

# 句末标点与换行都可以作为块边界
_BOUNDARIES = "。！？!?；;…\n"


def _snap(text: str, start: int, hard_end: int, size: int) -> int:
    """把块尾调整到 [start + size//2, hard_end] 内最靠后的句子边界。

    找不到合适边界时返回 hard_end（按字符硬切），保证块长度不超过 size。
    """
    floor = start + max(1, size // 2)
    for index in range(hard_end - 1, floor - 1, -1):
        if text[index] in _BOUNDARIES:
            return index + 1
    return hard_end


def chunk_text(text: str, size: int = 500, overlap: int = 80) -> list[str]:
    """把文本切成若干块，每块不超过 size 个字符，相邻块重叠约 overlap 个字符。"""
    if size <= 0:
        raise ValueError("size 必须为正整数")
    if overlap < 0 or overlap >= size:
        raise ValueError("overlap 必须满足 0 <= overlap < size")

    normalized = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        return []

    total = len(normalized)
    chunks: list[str] = []
    pos = 0

    while pos < total:
        while pos < total and normalized[pos].isspace():
            pos += 1
        if pos >= total:
            break

        hard_end = min(pos + size, total)
        end = total if hard_end == total else _snap(normalized, pos, hard_end, size)

        chunk = normalized[pos:end].strip()
        if chunk:
            chunks.append(chunk)

        if end >= total:
            break

        # 下一块从 end - overlap 开始：重叠量精确，且必定前进
        pos = max(end - overlap, pos + 1)

    return chunks
