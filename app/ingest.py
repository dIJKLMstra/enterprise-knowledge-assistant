"""文档导入 CLI：读取文件 → 切分 → embedding → 写入 pgvector。

用法示例：
    python -m app.ingest data/samples --provider fake --dry-run
    python -m app.ingest data/samples --provider openai
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from psycopg.rows import dict_row

from .acl import (
    DEFAULT_DOCUMENT_TAGS,
    normalize_tags,
    parse_frontmatter,
    resolve_document_tags,
)
from .chunking import CHUNKER_VERSION, Passage, chunk_text
from .config import PROJECT_ROOT, Settings, default_model_for
from .db import format_vector
from .embedding import EmbeddingError, build_embedder
from .pdf import read_pdf
from .word import read_word

SUPPORTED_SUFFIXES = {".md", ".markdown", ".txt", ".docx", ".pdf"}
SKIP_DIRS = {".git", ".venv", "node_modules", "__pycache__", "pgdata", ".kilo", ".codewhale"}

# 参与“是否需要重新入库”判断的全部字段。名单之外的列变化不触发重嵌。
# acl_tags 刻意不在这里：权限变了向量没变，重建一次毫无意义（见 ingest_file 的 acl 分支）。
STALENESS_COLUMNS = (
    "content_hash",
    "embedding_provider",
    "embedding_model",
    "embedding_dim",
    "chunk_size",
    "chunk_overlap",
    "max_seq_length",
    "chunker_version",
)


@dataclass
class FileResult:
    path: str
    chunks: int
    status: str  # inserted / updated / skipped / removed / empty / acl / failed
    detail: str = ""


@dataclass(frozen=True)
class IngestParams:
    """与向量有效性绑定的参数；任一项变化都需要重新入库。"""

    provider: str
    model: str
    dim: int
    chunk_size: int
    chunk_overlap: int
    # 实际生效的模型输入上限（token）。fake/openai 等与长度无关的 provider 用 0。
    # 它决定长块会不会被截断，所以必须进签名：否则调小上限后旧向量会被误判为有效。
    max_seq_length: int = 0
    chunker_version: int = CHUNKER_VERSION

    def signature(self, content_hash: str) -> tuple:
        return (
            content_hash,
            self.provider,
            self.model,
            self.dim,
            self.chunk_size,
            self.chunk_overlap,
            self.max_seq_length,
            self.chunker_version,
        )


def validate_params(params: IngestParams) -> None:
    if params.dim <= 0:
        raise ValueError(f"embedding 维度必须为正整数，当前 {params.dim}")
    if params.max_seq_length < 0:
        raise ValueError(
            f"max_seq_length 必须 >= 0（0 表示不适用），当前 {params.max_seq_length}"
        )
    if params.chunk_size <= 0:
        raise ValueError(f"chunk_size 必须为正整数，当前 {params.chunk_size}")
    if not 0 <= params.chunk_overlap < params.chunk_size:
        raise ValueError(
            f"chunk_overlap 必须满足 0 <= overlap < chunk_size，"
            f"当前 overlap={params.chunk_overlap}, size={params.chunk_size}"
        )


def iter_files(target: Path) -> list[Path]:
    if target.is_file():
        if target.suffix.lower() == ".docx" and target.name.startswith("~$"):
            return []
        return [target]
    if not target.is_dir():
        raise FileNotFoundError(f"路径不存在: {target}")

    files: list[Path] = []
    for path in sorted(target.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in SUPPORTED_SUFFIXES:
            continue
        if path.suffix.lower() == ".docx" and path.name.startswith("~$"):
            continue
        relative = path.relative_to(target)
        if any(part in SKIP_DIRS for part in relative.parts):
            continue
        if any(part.startswith(".") for part in relative.parts):
            continue
        files.append(path)
    return files


def read_text(path: Path) -> str:
    """严格 UTF-8（容忍 BOM）。非 UTF-8 直接报错，不静默写入乱码。"""
    try:
        return path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError(
            f"不是 UTF-8 编码（{exc.reason}，位置 {exc.start}）。"
            "请先转码：iconv -f GB18030 -t UTF-8 文件 > 新文件"
        ) from exc


def extract_title(text: str, fallback: str) -> str:
    match = re.search(r"^\s*#\s+(.+?)\s*$", text, re.MULTILINE)
    return match.group(1) if match else fallback


@dataclass
class ParsedDocument:
    passages: list[Passage]
    acl_tags: tuple[str, ...]
    title: str
    pdf_data: bytes | None = None

    def chunks(self, size: int, overlap: int) -> list[Passage]:
        result = []
        for passage in self.passages:
            parts = chunk_text(passage.text, size=size, overlap=overlap)
            for index, text in enumerate(parts, start=1):
                location = passage.location
                if location and len(parts) > 1:
                    location += f"（片段 {index}/{len(parts)}）"
                result.append(Passage(text, location, passage.page_number))
        return result

    def content_hash(self) -> str:
        if self.pdf_data is not None:
            return hashlib.sha256(self.pdf_data).hexdigest()
        if len(self.passages) == 1 and self.passages[0].location is None:
            # Preserve existing Markdown/TXT signatures and citation links.
            content = self.passages[0].text
        else:
            content = json.dumps([(p.location, p.text) for p in self.passages], ensure_ascii=False)
        return hashlib.sha256(content.encode("utf-8")).hexdigest()


def read_document(path: Path, default_acl: tuple[str, ...] = DEFAULT_DOCUMENT_TAGS) -> ParsedDocument:
    if path.suffix.lower() in {".docx", ".pdf"}:
        pdf_data = path.read_bytes() if path.suffix.lower() == ".pdf" else None
        passages = read_pdf(pdf_data) if pdf_data is not None else read_word(path)
        meta_block = {}
        # Honor a leading ACL block even when Word uses soft breaks within a paragraph.
        first_line = passages[0].text.lstrip("\ufeff \t\r\n").split("\n", 1)[0] if passages else ""
        if first_line.startswith("--") or first_line == "-":
            raw = "\n".join(p.text for p in passages)
            meta_block, body = parse_frontmatter(raw)
            skip = len(raw.splitlines()) - len(body.splitlines())
            remaining = []
            for passage in passages:
                lines = passage.text.splitlines()
                if skip < len(lines):
                    remaining.append(Passage("\n".join(lines[skip:]), passage.location, passage.page_number))
                skip = max(0, skip - len(lines))
            passages = remaining
        tags = resolve_document_tags(meta_block, default_tags=default_acl)
        return ParsedDocument(passages, tags, path.stem, pdf_data)

    raw_text = read_text(path)
    meta_block, text = parse_frontmatter(raw_text)
    tags = resolve_document_tags(meta_block, default_tags=default_acl)
    return ParsedDocument([Passage(text)], tags, extract_title(text, path.stem))


def source_path_for(path: Path) -> str:
    """相对项目根目录的统一身份，避免同一文件因扫描起点不同产生两条记录。"""
    try:
        return str(path.resolve().relative_to(PROJECT_ROOT))
    except ValueError:
        return str(path.resolve())


def _fetch_existing(conn, rel: str) -> dict | None:
    # acl_tags 不在 STALENESS_COLUMNS 里（它不影响向量），但需要读出来做比较，
    # 所以单独列出，与签名校验用的列区分开。
    columns = ", ".join(STALENESS_COLUMNS)
    with conn.cursor(row_factory=dict_row) as cur:
        return cur.execute(
            f"""
            SELECT id, acl_tags, {columns}
            FROM documents WHERE source_path = %s
            """,
            (rel,),
        ).fetchone()


def ingest_file(
    conn,
    path: Path,
    embedder,
    params: IngestParams,
    *,
    force: bool,
    default_acl: tuple[str, ...] = DEFAULT_DOCUMENT_TAGS,
) -> FileResult:
    rel = source_path_for(path)
    document = read_document(path, default_acl)
    acl_tags = document.acl_tags
    chunks = document.chunks(params.chunk_size, params.chunk_overlap)

    with conn.transaction():
        existing = _fetch_existing(conn, rel)

        if not chunks:
            if existing:
                conn.execute("DELETE FROM documents WHERE id = %s", (existing["id"],))
                return FileResult(rel, 0, "removed", "文件已无有效文本，旧记录已删除")
            return FileResult(rel, 0, "empty", "没有可切分的文本")

        # content_hash 只覆盖正文（frontmatter 之外）：改 acl 不应被当成内容变更。
        content_hash = document.content_hash()
        signature = params.signature(content_hash)
        unchanged = (
            existing is not None
            and not force
            and tuple(existing[column] for column in STALENESS_COLUMNS) == signature
        )
        if unchanged:
            stored_acl = tuple(existing["acl_tags"] or ())
            if stored_acl == acl_tags:
                return FileResult(rel, len(chunks), "skipped", "内容与向量参数均未变化")
            # 向量没变，只是权限变了：只更新 ACL，不白烧一次重嵌。
            conn.execute(
                "UPDATE documents SET acl_tags = %s, updated_at = now() WHERE id = %s",
                (list(acl_tags), existing["id"]),
            )
            return FileResult(
                rel,
                len(chunks),
                "acl",
                f"仅权限变化: {list(stored_acl)} -> {list(acl_tags)}",
            )

        vectors = embedder.embed([chunk.text for chunk in chunks])
        if len(vectors) != len(chunks):
            raise EmbeddingError(
                f"返回 {len(vectors)} 个向量，但有 {len(chunks)} 个 chunk，拒绝部分写入"
            )

        title = document.title
        byte_size = sum(len(p.text.encode("utf-8")) for p in document.passages)
        meta = (
            content_hash,
            title,
            byte_size,
            params.provider,
            params.model,
            params.dim,
            params.chunk_size,
            params.chunk_overlap,
            params.max_seq_length,
            params.chunker_version,
            list(acl_tags),
            document.pdf_data,
        )

        if existing:
            doc_id = existing["id"]
            status = "updated"
            if content_hash == existing["content_hash"]:
                reason = (
                    "仅派生参数变化: "
                    f"{existing['embedding_provider']}/{existing['embedding_model']} "
                    f"dim={existing['embedding_dim']} size={existing['chunk_size']} "
                    f"overlap={existing['chunk_overlap']} "
                    f"max_seq={existing['max_seq_length']} "
                    f"chunker=v{existing['chunker_version']}"
                )
            else:
                reason = "文件内容变化"
            conn.execute(
                """
                UPDATE documents
                SET content_hash = %s, title = %s, byte_size = %s,
                    embedding_provider = %s, embedding_model = %s, embedding_dim = %s,
                    chunk_size = %s, chunk_overlap = %s, max_seq_length = %s,
                    chunker_version = %s, acl_tags = %s, pdf_data = %s, updated_at = now()
                WHERE id = %s
                """,
                (*meta, doc_id),
            )
            conn.execute("DELETE FROM chunks WHERE document_id = %s", (doc_id,))
        else:
            doc_id = conn.execute(
                """
                INSERT INTO documents (
                    source_path, content_hash, title, byte_size,
                    embedding_provider, embedding_model, embedding_dim,
                    chunk_size, chunk_overlap, max_seq_length, chunker_version, acl_tags, pdf_data
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (rel, *meta),
            ).fetchone()[0]
            status = "inserted"
            reason = ""

        rows = [
            (doc_id, index, chunk.text, chunk.location, chunk.page_number, len(chunk.text), format_vector(vector))
            for index, (chunk, vector) in enumerate(zip(chunks, vectors))
        ]
        with conn.cursor() as cur:
            cur.executemany(
                """
                INSERT INTO chunks (document_id, chunk_index, content, source_location, page_number, char_count, embedding)
                VALUES (%s, %s, %s, %s, %s, %s, %s::vector)
                """,
                rows,
            )

    return FileResult(rel, len(rows), status, reason)


def find_missing(conn, seen: set[str]) -> list[str]:
    rows = conn.execute("SELECT source_path FROM documents ORDER BY source_path").fetchall()
    return [row[0] for row in rows if row[0] not in seen]


def delete_documents(conn, paths: list[str]) -> None:
    if not paths:
        return
    with conn.transaction():
        conn.execute("DELETE FROM documents WHERE source_path = ANY(%s)", (paths,))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="导入文档到 pgvector")
    parser.add_argument("paths", nargs="*", default=["data/samples"], help="文件或目录（默认 data/samples）")
    parser.add_argument("--provider", help="local / fake / openai，覆盖 EMBEDDING_PROVIDER")
    parser.add_argument("--model", help="embedding 模型名，覆盖 EMBEDDING_MODEL")
    parser.add_argument(
        "--dim",
        type=int,
        help="向量维度，覆盖 EMBEDDING_DIM（local 下仅用于校验模型维度）",
    )
    parser.add_argument("--chunk-size", type=int, help="每块字符数，覆盖 CHUNK_SIZE")
    parser.add_argument("--chunk-overlap", type=int, help="块间重叠字符数，覆盖 CHUNK_OVERLAP")
    parser.add_argument("--force", action="store_true", help="内容未变化也重新切分入库")
    parser.add_argument(
        "--acl",
        help=(
            "本次导入的默认可见组（逗号分隔），例如 --acl public,hr。"
            "文件 frontmatter 里的 acl: 优先于它；两者都没有时默认 public。"
            "传空串表示无人可见（相当于封存）。"
        ),
    )
    parser.add_argument("--reset", action="store_true", help="删除并重建 chunks/documents 表")
    parser.add_argument("--no-index", action="store_true", help="不建向量索引（维度超过 2000 时使用）")
    parser.add_argument(
        "--prune",
        action="store_true",
        help="删除扫描目录中已不存在的文档（需全部 target 为目录；先打印清单）",
    )
    parser.add_argument("--dry-run", action="store_true", help="只切分统计，不连数据库")
    return parser


def _fail(message: str) -> int:
    print(f"错误: {message}", file=sys.stderr)
    return 2


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    try:
        settings = Settings.from_env()
    except ValueError as exc:
        return _fail(f"配置无效: {exc}")

    provider = (args.provider or settings.embedding_provider).strip()
    # 模型与维度统一从配置推导：local 的默认模型已是 bge-m3，
    # 维度留 None 表示「由模型决定」，不再为 local 单开一条分支。
    # 命令行换 provider 时，模型默认值必须跟着换，否则签名会凭空变化。
    if args.model:
        model = args.model
    elif provider.lower() == settings.embedding_provider:
        model = settings.embedding_model
    else:
        model = default_model_for(provider)
    dim = args.dim if args.dim is not None else settings.embedding_dim
    chunk_size = args.chunk_size if args.chunk_size is not None else settings.chunk_size
    chunk_overlap = (
        args.chunk_overlap if args.chunk_overlap is not None else settings.chunk_overlap
    )

    try:
        embedder = build_embedder(
            provider,
            model=model,
            dim=dim,
            api_key=settings.openai_api_key,
            base_url=settings.openai_base_url,
            batch_size=settings.embedding_batch_size,
            max_seq_length=settings.embedding_max_seq_length,
            device=settings.embedding_device,
        )
    except Exception as exc:  # noqa: BLE001 - CLI 边界统一转成可读错误
        return _fail(f"初始化 embedding 失败: {exc}")

    params = IngestParams(
        provider=provider,
        # 以 embedder 实际加载的模型名为准：参数签名必须反映「真正用了什么」，
        # 否则默认值和命令行写法差异会造成无谓的整体重嵌。
        model=getattr(embedder, "model", None) or embedder.name.split(":", 1)[-1],
        dim=embedder.dim,
        chunk_size=chunk_size,
        chunk_overlap=chunk_overlap,
        # 记录落在生产路径上的那个上限，而不是配置里写的值：
        # FakeEmbedder / OpenAIEmbedder 没有这个属性，记 0（与长度无关）。
        max_seq_length=int(getattr(embedder, "max_seq_length", 0) or 0),
    )
    try:
        validate_params(params)
    except ValueError as exc:
        return _fail(str(exc))
    if params.chunk_overlap > params.chunk_size // 2:
        print(
            f"警告: overlap={params.chunk_overlap} 超过 size={params.chunk_size} 的一半，"
            "块数会显著增加（每块只前进很少的字符）。",
            file=sys.stderr,
        )

    # 未给 --acl 时用 public；显式给空串则得到空元组（无人可见）。
    # 这个区别很重要：一个是“没指定”，一个是“主动封存”。
    default_acl = (
        DEFAULT_DOCUMENT_TAGS if args.acl is None else normalize_tags(args.acl)
    )

    targets = [Path(p) for p in (args.paths or ["data/samples"])]
    targets = [p if p.is_absolute() else (PROJECT_ROOT / p) for p in targets]

    try:
        files: list[Path] = []
        for target in targets:
            files.extend(iter_files(target))
    except FileNotFoundError as exc:
        return _fail(str(exc))

    if not files:
        return _fail(f"没有找到可导入的文本文件（后缀 {sorted(SUPPORTED_SUFFIXES)}）")

    if args.prune and any(target.is_file() for target in targets):
        return _fail(
            "--prune 会删除扫描范围之外的所有文档，因此只允许 target 为目录，"
            "避免单文件导入误删其他文档。"
        )

    print(f"embedding: {embedder.name} (dim={embedder.dim})")
    print(
        f"切分: size={params.chunk_size} overlap={params.chunk_overlap} "
        f"(chunker v{CHUNKER_VERSION})"
        + (f" | max_seq={params.max_seq_length}" if params.max_seq_length else "")
    )
    print(f"文件: {len(files)} 个，来自 {', '.join(str(t) for t in targets)}")

    if args.dry_run:
        total = 0
        failed = 0
        for path in files:
            try:
                # dry-run 也要过 frontmatter 校验：它是「写库前先看一遂」的路径，
                # 没闭合的 frontmatter 必须在这里就报，而不是等到真入库才失败。
                document = read_document(path, default_acl)
                acl_tags = document.acl_tags
                chunks = document.chunks(params.chunk_size, params.chunk_overlap)
            except ValueError as exc:
                print(f"  {source_path_for(path):<45} {'-':>3} 失败: {exc}")
                failed += 1
                continue
            total += len(chunks)
            sizes = f"{min(len(c.text) for c in chunks)}-{max(len(c.text) for c in chunks)}" if chunks else "-"
            acl = ",".join(acl_tags) if acl_tags else "（封存）"
            print(
                f"  {source_path_for(path):<45} {len(chunks):>3} chunks  "
                f"字符数 {sizes}  acl={acl}"
            )
        summary = f"\n[dry-run] 共 {total} chunks，未写入数据库"
        if failed:
            # 有文件过不了校验就返回非 0：dry-run 的作用是「写库前先确认」，
            # 报错了还返回 0 会让脚本把它当成通过。
            print(f"{summary}；{failed} 个文件校验失败", file=sys.stderr)
            return 1
        print(summary)
        return 0

    from . import db

    try:
        conn = db.connect(settings.database_url)
    except Exception as exc:  # noqa: BLE001
        print(f"连接数据库失败: {exc}", file=sys.stderr)
        print("检查: docker compose up -d 是否已启动 pgvector，以及 DATABASE_URL 是否正确", file=sys.stderr)
        return 1

    results: list[FileResult] = []
    removed: list[str] = []
    try:
        try:
            db.ensure_schema(conn, params.dim, reset=args.reset, with_index=not args.no_index)
        except db.SchemaError as exc:
            return _fail(str(exc))

        for path in files:
            try:
                result = ingest_file(
                    conn,
                    path,
                    embedder,
                    params,
                    force=args.force,
                    default_acl=default_acl,
                )
            except Exception as exc:  # noqa: BLE001 - 单文件失败不阻断整批
                conn.rollback()
                result = FileResult(source_path_for(path), 0, "failed", str(exc))
            results.append(result)
            detail = f"  {result.detail}" if result.detail else ""
            print(f"  {result.path:<45} {result.chunks:>3} chunks  {result.status}{detail}")

        if args.prune:
            candidates = find_missing(conn, {source_path_for(p) for p in files})
            conn.rollback()
            if candidates:
                print("\n--prune 将删除以下文档（扫描范围之外）：")
                for path in candidates:
                    print(f"  - {path}")
                delete_documents(conn, candidates)
                removed = candidates

        doc_count, chunk_count = conn.execute(
            "SELECT (SELECT count(*) FROM documents), (SELECT count(*) FROM chunks)"
        ).fetchone()
        conn.commit()
    finally:
        conn.close()

    for path in removed:
        print(f"  {path:<45}   removed  本次扫描中不存在")

    by_status: dict[str, int] = {}
    for result in results:
        by_status[result.status] = by_status.get(result.status, 0) + 1
    if removed:
        by_status["removed"] = by_status.get("removed", 0) + len(removed)

    print(
        "\n完成: "
        + ", ".join(f"{status} {count}" for status, count in sorted(by_status.items()))
        + f" | 数据库现有 documents={doc_count} chunks={chunk_count}"
    )
    return 1 if by_status.get("failed") else 0


if __name__ == "__main__":
    raise SystemExit(main())
