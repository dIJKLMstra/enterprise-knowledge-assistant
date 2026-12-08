"""文本切分。

按字符数控制块大小（中文场景比 token 更直观），块边界优先吸附到句子/行尾，
块之间保留可配置的字符重叠，避免一句话被切断后语义丢失。
"""

from __future__ import annotations

import re
from bisect import bisect_right
from collections.abc import Iterator
from dataclasses import dataclass


@dataclass(frozen=True)
class Passage:
    text: str
    location: str | None = None
    page_number: int | None = None
    spans: list[dict] | None = None


# 切分算法版本。算法行为变化时递增，让 ingest 知道旧块需要重切。
# 1: 句子装箱 + 原子片段回退（overlap 可能退化为 0，块数可能爆炸）
# 2: 字符窗口 + 句子边界吸附，overlap 精确生效
# 3: 同一字符窗口可跨段、行和页，并保存每个来源在窗口内的范围。
CHUNKER_VERSION = 3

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


def _windows(text: str, size: int, overlap: int) -> Iterator[tuple[int, int]]:
    """把文本切成若干块，每块不超过 size 个字符，相邻块重叠约 overlap 个字符。"""
    if size <= 0:
        raise ValueError("size 必须为正整数")
    if overlap < 0 or overlap >= size:
        raise ValueError("overlap 必须满足 0 <= overlap < size")

    total = len(text)
    pos = 0

    while pos < total:
        while pos < total and text[pos].isspace():
            pos += 1
        if pos >= total:
            break

        hard_end = min(pos + size, total)
        end = total if hard_end == total else _snap(text, pos, hard_end, size)

        trimmed_end = pos + len(text[pos:end].rstrip())
        yield pos, trimmed_end

        if end >= total:
            break

        # 下一块从 end - overlap 开始：重叠量精确，且必定前进
        pos = max(end - overlap, pos + 1)


def _normalize(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n").strip()


def chunk_text(text: str, size: int = 500, overlap: int = 80) -> list[str]:
    text = _normalize(text)
    return [text[start:end] for start, end in _windows(text, size, overlap)]


def chunk_passages(passages: list[Passage], size: int, overlap: int) -> list[Passage]:
    """Map document-wide windows back to the exact portions of their source units."""
    units = []
    if len(passages) == 1 and passages[0].location is None:
        text = _normalize(passages[0].text)
        # Blank lines delimit prose paragraphs. A Markdown heading also starts a unit.
        offset = 0
        start = None
        heading = ""
        for line in text.splitlines(keepends=True):
            stripped = line.strip()
            title = re.match(r"^#{1,6}[ \t]+(.+)", stripped)
            if start is not None and (not stripped or title):
                units.append((start, offset, label, None))
                start = None
            if title:
                heading = title[1]
            if stripped and start is None:
                start = offset
                label = f"正文第 {len(units) + 1} 段"
                if heading:
                    label += f"（{heading}）"
            offset += len(line)
            if title:
                units.append((start, offset, label, None))
                start = None
        if start is not None:
            units.append((start, offset, label, None))
    else:
        parts = []
        offset = 0
        for passage in passages:
            part = _normalize(passage.text)
            if not part:
                continue
            parts.append(part)
            units.append((offset, offset + len(part), passage.location, passage.page_number))
            offset += len(part) + 2
        text = "\n\n".join(parts)

    ends = [unit[1] for unit in units]
    chunks = []
    for start, end in _windows(text, size, overlap):
        spans = []
        index = bisect_right(ends, start)
        while index < len(units) and units[index][0] < end:
            left, right, location, page = units[index]
            first, last = max(left, start), min(right, end)
            spans.append({
                "start": first - start,
                "end": last - start,
                "source_start": first - left,
                "location": location,
                "page_number": page,
            })
            index += 1
        location = spans[0]["location"]
        if len(spans) > 1:
            location += " 至 " + spans[-1]["location"]
        chunks.append(Passage(text[start:end], location, spans[0]["page_number"], spans))
    return chunks
