"""离线校验 W5 题面、语料引用与权限，并执行七条工具机制题。"""

from __future__ import annotations

import json
import sys

from app.acl import normalize_tags
from app.config import PROJECT_ROOT, Settings
from app.ingest import ParsedDocument, iter_files, read_document
from scripts.run_eval import CASES_PATH, MECHANISM, matches, run_mechanism_case

CORPUS_DIR = PROJECT_ROOT / "data" / "samples"

EXPECTED_COUNTS = {
    "permission": 6, "missing-args": 4, "tool-failure": 3,
    "normal-qa": 6, "cross-document": 6, "unanswerable": 5,
}
EXPECTED_TOTAL = 30


def validate_structure(doc: dict) -> list[str]:
    """结构与引用标签的自洽性。不需要库，也不碰业务代码。"""
    problems: list[str] = []
    cases = doc.get("cases", [])
    by_id = {case["id"]: case for case in cases}

    if len(cases) != EXPECTED_TOTAL:
        problems.append(f"用例数应为 {EXPECTED_TOTAL}，实际 {len(cases)}")
    if len(by_id) != len(cases):
        problems.append("存在重复 id")

    counts: dict[str, int] = {}
    for case in cases:
        category = case.get("category", "?")
        counts[category] = counts.get(category, 0) + 1
    for category, expected in EXPECTED_COUNTS.items():
        if counts.get(category, 0) != expected:
            problems.append(f"{category} 应为 {expected} 条，实际 {counts.get(category, 0)}")

    inventory = doc["meta"]["corpus"]["chunk_inventory"]
    valid_labels = {
        f"{path.rsplit('/', 1)[-1]}#{index}"
        for path, indexes in inventory.items()
        for index in indexes
    }
    declared_total = sum(len(indexes) for indexes in inventory.values())
    if declared_total != doc["meta"]["corpus"]["chunks"]:
        problems.append(
            f"chunk_inventory 合计 {declared_total} 与 corpus.chunks "
            f"{doc['meta']['corpus']['chunks']} 不符"
        )

    corpus = _load_corpus()
    acl_of = {name: doc.acl_tags for name, doc in corpus.items()} if corpus else None
    if acl_of is None:
        problems.append(f"读不到语料目录 {CORPUS_DIR}，无法校验 ACL 可见集合")

    for case in cases:
        cid = case["id"]
        expect = case.get("expect", {})
        for label in expect.get("citations_must_include", []):
            if label not in valid_labels:
                problems.append(f"{cid}.citations_must_include: 未知引用标签 {label!r}")

        allowed = expect.get("citations_subset_documents", [])
        if not isinstance(allowed, list):
            problems.append(f"{cid}: citations_subset_documents 必须是列表")
            allowed = []
        for name in allowed:
            if acl_of is not None and name not in acl_of:
                problems.append(f"{cid}: citations_subset_documents 含不存在的文档 {name!r}")

        # must_include 的文档必须落在允许集合内，否则题面自相矛盾
        for label in expect.get("citations_must_include", []):
            doc_name = label.rsplit("#", 1)[0]
            if doc_name not in allowed:
                problems.append(
                    f"{cid}: must_include {label!r} 所在文档不在 citations_subset_documents 内"
                )

        # 关键校验：允许集合必须恰好等于该身份按 ACL 可见的文档集合。
        # 语料扩容、ACL 改动、题面过期，都会在这里变红，而不是静默失效。
        if acl_of is not None and "principal_tags" in case:
            expected_docs = _visible_documents(case["principal_tags"], acl_of)
            if sorted(allowed) != expected_docs:
                missing = sorted(set(expected_docs) - set(allowed))
                extra = sorted(set(allowed) - set(expected_docs))
                problems.append(
                    f"{cid}: 可见文档集合与 ACL 不符（身份 {case['principal_tags']}）"
                    f" 漏了 {missing} 多了 {extra}"
                )

        # 禁止词不得出现在该身份可见的任何文档里。
        # 一旦出现，拒答题必然失败，而失败会伪装成「ACL 泄漏」—— 排查方向全错。
        # 扩语料时最容易踩：新加的 public 文档里写了个「600 元」，P2 就永远红。
        # 跨文档题：必须覆盖的文档要在可见集合内
        cover = expect.get("citations_must_cover_documents", [])
        for name in cover:
            if name not in allowed:
                problems.append(
                    f"{cid}: citations_must_cover_documents 含不可见文档 {name!r}"
                )
        if case["category"] == "cross-document" and len(cover) < 2:
            problems.append(
                f"{cid}: 跨文档题必须声明至少两个 citations_must_cover_documents"
            )

        banned = expect.get("answer_must_not_contain_any", [])
        if banned and corpus:
            for name in allowed:
                if name not in corpus:
                    continue
                flat_body = _normalize(" ".join(p.text for p in corpus[name].passages))
                for word in banned:
                    if _normalize(word) in flat_body:
                        problems.append(
                            f"{cid}: 禁止词 {word!r} 出现在可见文档 {name} 中 —— "
                            "该题会因为语料本身而必然失败，请换禁止词或换问题"
                        )

        for field in ("latency_ms", "tokens", "failure_category"):
            if field not in case:
                problems.append(f"{cid}: 缺 {field} 字段，基线跑完就无处回填/无法归因")

    if corpus:
        settings = Settings.from_env()
        chunked = {
            name: [part.text for part in document.chunks(settings.chunk_size, settings.chunk_overlap)]
            for name, document in corpus.items()
        }
        for case in cases:
            problems.extend(_check_answer_anchors(case, chunked))

    return problems


def _load_corpus() -> dict[str, ParsedDocument] | None:
    """按正式导入流程读取语料，复用其 ACL 和原文片段。"""
    if not CORPUS_DIR.is_dir():
        return None
    return {path.name: read_document(path) for path in iter_files(CORPUS_DIR)} or None


def _check_answer_anchors(case: dict, chunks: dict[str, list[str]]) -> list[str]:
    """answer_must_contain_all 的每一项，都必须能从 citations_must_include 指定的块里读到。

    这是「题面与语料一致」的核心自检：如果我把 「150」 锁在 entertainment#0，
    而 150 其实在 #1，这题就永远红，而失败看起来像「模型答错」。
    """
    cid = case["id"]
    expect = case["expect"]
    required = expect.get("answer_must_contain_all", [])
    anchors = expect.get("citations_must_include", [])
    if not required or not anchors:
        return []

    text = ""
    problems: list[str] = []
    for label in anchors:
        name, _, idx = label.rpartition("#")
        block = chunks.get(name, [])
        if not idx.isdigit() or int(idx) >= len(block):
            problems.append(f"{cid}: 锚点 {label} 不存在于当前切分")
            continue
        text += _normalize(block[int(idx)])

    for word in required:
        if not matches(word, text):
            problems.append(
                f"{cid}: 必含词 {word!r} 不在锚点块 {anchors} 中 —— "
                "题面说这些块能支撑答案，实际读不到，该题必然失败"
            )
    return problems


def _normalize(text: str) -> str:
    """删掉所有空白字符。

    禁止词与答案的比对都必须走这里。语料写「600 元」、题面写「600元」，
    精确子串匹配会让空格直接绕过检查 —— 实测踩过一次，不能靠人工注意。
    """
    return "".join(text.split())


def _visible_documents(principal: list[str], acl_of: dict[str, tuple[str, ...]]) -> list[str]:
    """与 SQL 的 `acl_tags && principal_tags` 同一语义：交集非空即可见。"""
    tags = set(normalize_tags(principal))
    if not tags:
        return []
    return sorted(name for name, acl in acl_of.items() if set(acl) & tags)


def main() -> int:
    if not CASES_PATH.exists():
        print(f"找不到题面：{CASES_PATH}", file=sys.stderr)
        return 2
    try:
        doc = json.loads(CASES_PATH.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        print(f"题面 JSON 非法：{exc}", file=sys.stderr)
        return 2

    structure_problems = validate_structure(doc)
    print(f"结构校验：{'通过' if not structure_problems else '失败'}")
    for problem in structure_problems:
        print(f"  ✗ {problem}")

    mechanism_failed = False
    skipped: list[str] = []
    print("机制题（缺参数 + 工具失败）：")
    for case in doc["cases"]:
        if case["category"] not in MECHANISM:
            skipped.append(case["id"])
            continue
        problems = run_mechanism_case(case).detail
        mechanism_failed = mechanism_failed or bool(problems)
        print(f"  {'✓' if not problems else '✗'} {case['id']:<3} {case['question']}")
        for problem in problems:
            print(f"      {problem}")

    print(
        f"未跑端到端 {len(skipped)} 条（依赖库与生成模型，用 scripts.run_eval 验证）："
        f"{', '.join(skipped)}"
    )

    if structure_problems or mechanism_failed:
        print("\n结论：题面与实现不一致，先修题面或修代码，再跑基线。")
        return 1
    print("\n结论：题面自洽，机制题 7 条与实现一致。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
