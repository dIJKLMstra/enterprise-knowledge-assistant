"""切分行为探针：验证块长度上限、重叠量、有无丢字。

用法：python -m scripts.probe_chunking
"""

from __future__ import annotations

from app.chunking import chunk_text

CASES = [
    ("短句", "。".join(f"第{i}句" for i in range(80)) + "。", 200, 40),
    ("长句", ("A" * 190 + "。") + ("B" * 200 + "。"), 200, 40),
    ("无标点", "x" * 5000, 500, 100),
    ("大重叠", "y" * 2000, 500, 400),
    ("markdown", "# 标题\n\n" + "\n\n".join(f"## 小节{i}\n\n正文内容。" for i in range(30)), 300, 60),
]

for label, text, size, overlap in CASES:
    chunks = chunk_text(text, size=size, overlap=overlap)
    lengths = [len(c) for c in chunks]
    overlaps = []
    for previous, current in zip(chunks, chunks[1:]):
        # 最长公共前后缀近似：用上一块尾部有多少字符出现在本块开头
        best = 0
        for k in range(1, min(len(previous), len(current), overlap) + 1):
            if current.startswith(previous[-k:]):
                best = k
        overlaps.append(best)
    print(
        f"{label:<10} chunks={len(chunks):>4} len={min(lengths)}-{max(lengths)} "
        f"max<=size={max(lengths) <= size} overlaps={overlaps[:6]}"
        f"{'...' if len(overlaps) > 6 else ''}"
    )
