"""Run fixed and loop on identical questions, with the production orchestrators and ACLs."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
import unicodedata
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import psycopg

from app.config import PROJECT_ROOT, Settings
from app.db import connect
from app.embedding import build_embedder
from app.generate import DeepSeekGenerator
from app.ingest import iter_files, read_document
from app.knowledge_loop import run_knowledge_loop
from app.orchestrator import DEFAULT_TOP_K, OrchestrationError, run_fixed_sequence
from app.tools import ToolContext

EVAL = PROJECT_ROOT / "docs/eval"
MODES = {"fixed": run_fixed_sequence, "loop": run_knowledge_loop}


def load_suite():
    suite = json.loads((EVAL / "paired.json").read_text())
    travel = json.loads((EVAL / "travel-formats.json").read_text())
    for fact in suite["facts"].values():
        if "travel_evidence" in fact:
            item = travel["evidence"][fact["travel_evidence"]]
            filename = travel["documents"][item["doc"]]["file"]
            fact.update(path="data/acceptance/travel/" + filename,
                        quote=item["text"], location=item["location"])
        else:
            fact["path"] = "data/samples/" + fact["source"]
    return suite


def compact(text):
    return "".join(unicodedata.normalize("NFKC", text).split())


def supports(chunk, fact):
    if chunk.source_path != fact["path"]:
        return False
    quote = compact(fact["quote"])
    if "location" not in fact:
        return quote in compact(chunk.content)
    return any(span["location"] == fact["location"]
               and quote in compact(chunk.content[span["start"]:span["end"]])
               for span in chunk.source_spans or ())


def grade(case, facts, tags, answer, retrieved):
    text = compact(re.sub(r"\[\d+\]|\*", "", answer.text))
    cited = [c.chunk for c in answer.citations]
    issues = []
    if any(not set(tags).intersection(c.acl_tags) for c in [*retrieved, *cited]):
        issues.append("不可见的检索结果或引用")
    if any(re.search(p, text) for p in case.get("forbidden", [])):
        issues.append("出现禁止答案")
    if answer.unsupported or answer.invalid_refs:
        issues.append("结论无依据或引用无效")
    verdict = case.get("verdict", "answer")
    if verdict == "refuse" and not answer.refused:
        issues.append("应拒答")
    if verdict == "answer" and answer.refused:
        issues.append("应作答")
    if verdict == "partial" and not re.search(case["gap"], text):
        issues.append("未说明证据缺口")
    checks = {}
    for key in case["facts"]:
        fact = facts[key]
        content = all(re.search(pattern, text) for pattern in fact["patterns"])
        evidence = any(supports(c, fact) for c in cited)
        checks[key] = {"content": content, "evidence": evidence}
        if not content:
            issues.append(key + " 缺答案点")
        if not evidence:
            issues.append(key + " 缺引用原文")
    return checks, issues


def run_mode(mode, case, suite, ctx):
    start = time.perf_counter()
    row = {"answer": "", "citations": [], "facts": {}, "issues": []}
    try:
        result = MODES[mode](ctx, case["question"], top_k=DEFAULT_TOP_K)
    except OrchestrationError as exc:
        events, usage = exc.events, exc.usage
        row["issues"] = ["运行失败 " + exc.stop_reason]
        # Fixed-mode tool failures can have unknown, unreported provider usage.
        tokens = usage.total_tokens if mode == "loop" and usage.complete else None
    else:
        answer = result.answer
        events, usage = result.events, result.usage
        tokens = answer.prompt_tokens + answer.completion_tokens
        if usage is not None:
            tokens = usage.total_tokens if usage.complete else None
        row.update(answer=answer.text, citations=[c.chunk.label for c in answer.citations])
        row["facts"], row["issues"] = grade(case, suite["facts"], ctx.principal_tags, answer, result.chunks)
    row.update(seconds=round(time.perf_counter() - start, 3), tokens=tokens,
               searches=sum(e.tool == "search_documents" for e in events))
    return row


def summary(rows):
    counts = Counter()
    for pair in rows:
        f, l = pair["fixed"], pair["loop"]
        ok = (not f["issues"], not l["issues"])
        key = {(True, True): "both_pass", (False, True): "loop_gain",
               (True, False): "loop_loss", (False, False): "both_fail"}[ok]
        counts[key] += 1
        if all(ok) and l["seconds"] > f["seconds"]:
            counts["both_pass_loop_slower"] += 1
    return {key: counts[key] for key in ("both_pass", "loop_gain", "loop_loss", "both_fail", "both_pass_loop_slower")}


def inventory(conn):
    return conn.execute("""
        SELECT source_path, content_hash, acl_tags, embedding_provider, embedding_model,
               chunker_version, chunk_size, chunk_overlap, max_seq_length, embedding_dim
        FROM documents ORDER BY source_path
    """).fetchall()


def main():
    parser = argparse.ArgumentParser(description="20 道同题双跑，0 全过，1 有失败，2 配置或语料不可比")
    parser.add_argument("--check-index", action="store_true", help="只核对库中样例版本和权限")
    parser.add_argument("--cases", help="只跑指定题号，用逗号分隔")
    parser.add_argument("--output", type=Path, help="保存每题双模式的答案、证据得分、成本和汇总 JSON")
    args = parser.parse_args()
    suite = load_suite()
    cases = suite["cases"]
    if args.cases:
        ids = args.cases.split(",")
        lookup = {case["id"]: case for case in cases}
        if set(ids) - lookup.keys() or len(ids) != len(set(ids)):
            parser.error("未知或重复题号")
        cases = [lookup[i] for i in ids]
    settings = Settings.from_env()
    if not args.check_index and not settings.deepseek_api_key:
        parser.error("需配置真实生成模型 DEEPSEEK_API_KEY")
    started = datetime.now(timezone.utc).isoformat()
    with connect(settings.database_url) as conn:
        before = inventory(conn)
        indexed = {r[0]: r for r in before}
        # Refusal is meaningful only if the reference corpus was actually imported.
        for directory in ("data/samples", "data/acceptance/travel"):
            for path in iter_files(PROJECT_ROOT / directory):
                key = path.relative_to(PROJECT_ROOT).as_posix()
                expected = read_document(path)
                row = indexed.get(key)
                if row is None or row[1] != expected.content_hash() or set(row[2]) != set(expected.acl_tags):
                    parser.error(f"样例未导入、内容或权限已变化，请重新导入：{key}")
        if any(r[3:5] != (settings.embedding_provider, settings.embedding_model) for r in before):
            parser.error("索引和查询的 embedding 配置不一致")
        if args.check_index:
            print("样例内容、权限和 embedding 配置与当前索引一致。")
            return 0
        embedder = build_embedder(provider=settings.embedding_provider, model=settings.embedding_model,
                                  dim=settings.embedding_dim, api_key=settings.openai_api_key,
                                  base_url=settings.openai_base_url, batch_size=settings.embedding_batch_size,
                                  max_seq_length=settings.embedding_max_seq_length, device=settings.embedding_device)
        generator = DeepSeekGenerator(api_key=settings.deepseek_api_key, model=settings.deepseek_model,
                                      base_url=settings.deepseek_base_url)
        embedder.embed(["预热"])  # Keep local model startup out of the first measured request.
        rows = []
        for index, case in enumerate(cases):
            ctx = ToolContext(conn, embedder, tuple(suite["roles"][case["role"]]), generator)
            pair = {"id": case["id"], "group": case["group"], "role": case["role"], "question": case["question"]}
            for mode in (("fixed", "loop") if index % 2 == 0 else ("loop", "fixed")):
                conn.rollback()
                pair[mode] = run_mode(mode, case, suite, ctx)
                row = pair[mode]
                print(case["id"], mode, "; ".join(row["issues"]) or "通过",
                      f"{row['searches']} 次 / {row['seconds']}s / {row['tokens']} tokens", flush=True)
            rows.append(pair)
        conn.rollback()
        if before != inventory(conn):
            parser.error("评测期间索引发生变化，请重跑")
    report = dict(started=started, model=settings.deepseek_model, embedding=settings.embedding_model,
                  top_k=DEFAULT_TOP_K, documents=len(before),
                  corpus_sha256=hashlib.sha256(json.dumps(before, ensure_ascii=False).encode()).hexdigest(),
                  summary=summary(rows), cases=rows)
    if args.output:
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    print(report["summary"])
    return int(any(pair[m]["issues"] for pair in rows for m in MODES))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except psycopg.Error as exc:
        print(f"数据库操作失败（{type(exc).__name__}），请检查数据库连接及索引。", file=sys.stderr)
        sys.exit(2)
