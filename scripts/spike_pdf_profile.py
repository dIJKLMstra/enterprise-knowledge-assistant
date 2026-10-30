#!/usr/bin/env python3
"""PDF 语料画像探针：页数 / 文本层 / 字符密度 / 图片数。

用途是 spike 阶段判断「这批 PDF 值不值得上重解析器」，不是生产代码。
与 `scripts.probe_chunking` 同类：只读输入、不改库、不依赖项目配置。

    .venv/bin/python -m scripts.spike_pdf_profile data/pdfs
    .venv/bin/python -m scripts.spike_pdf_profile data/pdfs --json
    .venv/bin/python -m scripts.spike_pdf_profile data/pdfs --sample-pages 6

判读口径（与 docs/pdf-parsing-spike.md 一致）：

- text_layer=NO          纯扫描/图片页，必须 OCR
- chars_per_page < 600   图表主导，文本层存在但信息多半在图片里
- imgs_in_sample > 0     仅作提示，不等价于「需要 OCR」
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

CJK_RE = re.compile(r"[\u4e00-\u9fff]")
# 康熙部首 / 部首补充：源 PDF 用这些码位编码汉字时，检索会匹配不上正常汉字
RADICAL_RE = re.compile(r"[\u2e80-\u2eff\u2f00-\u2fdf]")
GARBLE_RE = re.compile(r"[\ufffd\x00-\x08\x0b\x0c\x0e-\x1f]")


def pick_pages(total: int, count: int) -> list[int]:
    """均匀采样，避免只看封面就下结论。"""
    if total <= count:
        return list(range(total))
    step = total / count
    return sorted({min(int(i * step), total - 1) for i in range(count)})


def profile_one(path: Path, sample_pages: int) -> dict:
    try:
        from pypdf import PdfReader
    except ImportError as exc:  # pragma: no cover - 环境问题，不是逻辑分支
        raise SystemExit(
            "需要 pypdf：`.venv/bin/pip install pypdf`（spike 分析用，未写入 requirements）"
        ) from exc

    reader = PdfReader(str(path))
    total = len(reader.pages)
    idx = pick_pages(total, sample_pages)
    chars = 0
    imgs = 0
    for i in idx:
        try:
            chars += len((reader.pages[i].extract_text() or "").strip())
            imgs += len(reader.pages[i].images)
        except Exception:  # noqa: BLE001 - 单个页面损坏不该让整批失败
            pass
    per_page = chars / max(len(idx), 1)
    return {
        "file": path.name,
        "pages": total,
        "bytes": path.stat().st_size,
        "sampled_pages": idx,
        "chars_per_page": round(per_page),
        "imgs_in_sample": imgs,
        "text_layer": per_page >= 20,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PDF 语料画像（页数/文本层/字符密度）")
    parser.add_argument("target", help="PDF 文件或目录")
    parser.add_argument("--sample-pages", type=int, default=6, help="每份采样页数")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args(argv)

    target = Path(args.target)
    if not target.exists():
        print(f"错误: 路径不存在 {target}", file=sys.stderr)
        return 2
    files = sorted(target.glob("*.pdf")) if target.is_dir() else [target]
    if not files:
        print(f"错误: {target} 下没有 .pdf", file=sys.stderr)
        return 2

    rows = []
    for path in files:
        try:
            rows.append(profile_one(path, args.sample_pages))
        except Exception as exc:  # noqa: BLE001
            rows.append({"file": path.name, "error": f"{type(exc).__name__}: {exc}"})

    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=1))
    else:
        print(f"{'file':32}{'pages':>6}{'chars/pg':>10}{'imgs':>6}  text_layer")
        for row in rows:
            if "error" in row:
                print(f"{row['file']:32}{'--':>6}{'--':>10}{'--':>6}  ERROR {row['error']}")
                continue
            print(
                f"{row['file']:32}{row['pages']:>6}{row['chars_per_page']:>10}"
                f"{row['imgs_in_sample']:>6}  {'YES' if row['text_layer'] else 'NO'}"
            )
        need_ocr = [r["file"] for r in rows if r.get("text_layer") is False]
        sparse = [r["file"] for r in rows if r.get("chars_per_page", 999) < 600 and r.get("text_layer")]
        print()
        print(f"需 OCR（无文本层）: {len(need_ocr)}/{len(rows)} {need_ocr}")
        print(f"图表主导（<600 字符/页）: {len(sparse)}/{len(rows)} {sparse}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
