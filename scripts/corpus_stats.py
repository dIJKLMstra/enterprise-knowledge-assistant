"""离线统计语料规模：字符数、chunk 数、ACL 分组。

不连库、不加载模型。用途是**导入前**确认语料够不够，避免「导完才发现只有 109 chunk」。
入库后复核仍以 `scripts/check_db` 为准 —— 这个脚本数的是切分层的账，不是库里的行。

用法：

    .venv/bin/python -m scripts.corpus_stats
    .venv/bin/python -m scripts.corpus_stats --dir data/samples --min-chunks 120

退出码：

    0  达标
    1  未达标（chunk 数或篇数不足）
    2  无法判定（目录不存在 / 有文件解析失败）
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from pathlib import Path

from app.acl import FrontmatterError, parse_frontmatter, resolve_document_tags
from app.chunking import CHUNKER_VERSION, chunk_text
from app.config import Settings

DOC_SUFFIXES = {".md", ".markdown", ".txt"}


def main() -> int:
    parser = argparse.ArgumentParser(description="离线统计语料规模与 ACL 分组")
    parser.add_argument("--dir", default="data/samples", help="语料目录")
    parser.add_argument("--min-chunks", type=int, default=120, help="chunk 总数下限")
    parser.add_argument("--min-docs", type=int, default=20, help="文档数下限")
    args = parser.parse_args()

    settings = Settings.from_env()
    root = Path(args.dir)
    if not root.is_dir():
        print(f"目录不存在：{root}", file=sys.stderr)
        return 2

    files = sorted(p for p in root.rglob("*") if p.suffix.lower() in DOC_SUFFIXES)
    if not files:
        print(f"{root} 下没有可导入的文档", file=sys.stderr)
        return 2

    size, overlap = settings.chunk_size, settings.chunk_overlap
    print(f"chunker v{CHUNKER_VERSION}  size={size}  overlap={overlap}  目录={root}\n")
    print(f"{'文档':<44} {'ACL':<16} {'字符':>6} {'chunk':>6}")
    print("-" * 78)

    total_chars = 0
    total_chunks = 0
    groups: Counter[str] = Counter()
    failures: list[str] = []

    for path in files:
        try:
            text = path.read_text(encoding="utf-8-sig")
            meta, body = parse_frontmatter(text)
        except (UnicodeDecodeError, FrontmatterError) as exc:
            failures.append(f"{path.name}: {type(exc).__name__}: {exc}")
            continue

        tags = resolve_document_tags(meta)
        chunks = chunk_text(body, size=size, overlap=overlap)
        total_chars += len(body)
        total_chunks += len(chunks)
        if tags:
            groups[tags[0]] += 1
        else:
            groups["（空=无人可见）"] += 1

        print(f"{path.name:<44} {','.join(tags) or '(空)':<16} {len(body):>6} {len(chunks):>6}")

    print("-" * 78)
    print(f"{'合计':<44} {'':<16} {total_chars:>6} {total_chunks:>6}")

    print("\nACL 分组：" + "  ".join(f"{k}={v}" for k, v in sorted(groups.items())))

    # 逐篇低于 2000 字符的单独点名：这是「文件数够了但 chunk 不够」的根源
    thin: list[str] = []
    for path in files:
        try:
            _, body = parse_frontmatter(path.read_text(encoding="utf-8-sig"))
        except Exception:  # noqa: BLE001
            continue
        if len(body) < 2000:
            thin.append(f"{path.name}({len(body)})")
    if thin:
        print(f"\n⚠ 低于 2000 字符的文档 {len(thin)} 篇：{'、'.join(thin)}")

    problems: list[str] = []
    if len(files) - len(failures) < args.min_docs:
        problems.append(f"文档数 {len(files) - len(failures)} < {args.min_docs}")
    if total_chunks < args.min_chunks:
        problems.append(f"chunk 总数 {total_chunks} < {args.min_chunks}")

    if failures:
        print("\n解析失败：")
        for item in failures:
            print(f"  ✗ {item}")
        return 2

    if problems:
        print("\n结论：未达标 —— " + "；".join(problems))
        return 1

    margin = total_chunks - args.min_chunks
    print(f"\n结论：达标。{len(files)} 篇 / {total_chunks} chunk，高出验收线 {margin} 个 chunk。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
