"""校验 `docs/eval/w5-decoupled-13.json` 的题面与实现是否仍然一致。

这个脚本**不测业务代码**，测的是「评测集本身有没有说谎」：

1. JSON 结构自洽（id 唯一、分类计数、引用标签真的存在于当前语料、
   `must_include` 必须落在 `subset_of` 内）；
2. 缺参数（M*）与工具失败（F*）七条，按题面写的预期实跑一遍 ——
   题面说会抛 `InvalidToolArgs`，实现就必须抛；说 `retrieve` 调用 0 次，
   就必须是 0 次（「先查库再拒绝」是最容易被漏掉的实现错误）。

权限类（P*）需要真实语料、embedding 与生成模型，默认跳过。跳过是**显式报告**，
不是静默略过 —— 与 `scripts/audit_permissions.py` 的口径一致。

用法：

    .venv/bin/python -m scripts.check_eval_cases

退出码三态（与 audit_permissions.py 一致）：

    0  题面自洽，机制题与实现一致
    1  题面与实现不一致
    2  无法判定（题面缺失或 JSON 非法）
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import Mock, patch

from app.acl import normalize_tags, parse_frontmatter, resolve_document_tags
from app.chunking import chunk_text
from scripts.run_eval import matches
from app.retrieve import RetrievedChunk
from app.generate import Answer
from app.tools import ToolContext, ToolRunner

CASES_PATH = Path(__file__).resolve().parent.parent / "docs" / "eval" / "w5-eval-30.json"
CORPUS_DIR = Path(__file__).resolve().parent.parent / "data" / "samples"

EXPECTED_COUNTS = {
    "permission": 6, "missing-args": 4, "tool-failure": 3,
    "normal-qa": 6, "cross-document": 6, "unanswerable": 5,
}
EXPECTED_TOTAL = 30

# 不需要库与生成模型的类别：题面写的是机制，执行一次就能判定。
MECHANISM_CATEGORIES = {"missing-args", "tool-failure"}

# F2 的前置是「上一次检索返回了这些 id」，题面里的 summary_available 必须与它一致。
FIXTURE_CHUNK_IDS = (10, 11, 12)


def _fixture_chunk(chunk_id: int) -> RetrievedChunk:
    return RetrievedChunk(
        chunk_id=chunk_id,
        document_id=chunk_id,
        source_path="data/samples/eval-fixture.md",
        title="fixture",
        chunk_index=0,
        content="fixture content",
        score=0.5,
        acl_tags=("public",),
    )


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
    acl_of = {name: acl for name, (acl, _) in corpus.items()} if corpus else None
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
                flat_body = _normalize(corpus.get(name, ((), ""))[1])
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
        chunked = _chunk_texts(corpus)
        for case in cases:
            problems.extend(_check_answer_anchors(case, chunked))

    return problems


def _load_corpus() -> dict[str, tuple[tuple[str, ...], str]] | None:
    """从 data/samples 读每篇的 (ACL, 正文)。权威来源是 frontmatter，不是题面。"""
    if not CORPUS_DIR.is_dir():
        return None
    result: dict[str, tuple[tuple[str, ...], str]] = {}
    for path in sorted(CORPUS_DIR.glob("*.md")):
        try:
            meta, body = parse_frontmatter(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - 解析失败交给 corpus_stats 报
            continue
        result[path.name] = (resolve_document_tags(meta), body)
    return result or None



def _chunk_texts(corpus: dict[str, tuple[tuple[str, ...], str]]) -> dict[str, list[str]]:
    """按与 ingest 相同的参数切分，得到 {文件名: [块正文...]}。"""
    from app.config import Settings

    settings = Settings.from_env()
    return {
        name: chunk_text(body, size=settings.chunk_size, overlap=settings.chunk_overlap)
        for name, (_, body) in corpus.items()
    }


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


def run_mechanism_case(case: dict) -> list[str]:
    """按题面的 invocation 实跑一次，返回不符合预期的描述列表。"""
    cid = case["id"]
    expect = case["expect"]
    invocation = case["invocation"]
    problems: list[str] = []

    retrieve_calls = {"n": 0}

    def fake_retrieve(conn, embedder, query, **kwargs):
        retrieve_calls["n"] += 1
        return [_fixture_chunk(i) for i in FIXTURE_CHUNK_IDS]

    generator = Mock(name="generator")
    # F1 的前置要跑一次真实的 answer_with_citations，生成器必须返回真正的
    # Answer 对象（返回 Mock 会让 parse_citations 在正则上炸）。
    generator.complete.return_value = Answer(text="年假 5 天 [1]。", model="fixture")
    ctx = ToolContext(
        conn=object(),
        embedder=Mock(name="embedder"),
        principal_tags=tuple(case.get("principal_tags", ["public"])),
        generator=generator,
    )
    runner = ToolRunner(ctx)

    def invoke() -> None:
        runner.call(invocation["tool"], dict(invocation.get("args", {})))

    # F3 的前提是 retrieve 自己抛错，与其它用例共用 fake_retrieve 会互相矛盾。
    retrieve_patch = (
        patch("app.tools.retrieve", side_effect=RuntimeError("库挂了"))
        if cid == "F3"
        else patch("app.tools.retrieve", side_effect=fake_retrieve)
    )

    raised: BaseException | None = None
    with retrieve_patch:
        # 前置动作必须也在 patch 之内：放在外面会打到真实 retrieve，
        # 于是 F1/F2 还没测就先把库查了一遍。
        if cid == "F1":
            runner.call("search_documents", {"query": "第一次检索"})
            runner.call(
                "answer_with_citations",
                {"question": "问", "chunk_ids": [FIXTURE_CHUNK_IDS[0]]},
            )
        elif cid == "F2":
            runner.call("search_documents", {"query": "第一次检索"})
        try:
            invoke()
        except BaseException as exc:  # noqa: BLE001 - 这里就是要接住被测异常
            raised = exc

    expected_raises = expect.get("raises")
    if expected_raises:
        actual = type(raised).__name__ if raised else None
        if actual != expected_raises:
            problems.append(
                f"{cid}: 抛的是 {actual or '没有异常'}，预期 {expected_raises}"
            )
    for forbidden in expect.get("not_raises", []):
        if raised is not None and type(raised).__name__ == forbidden:
            problems.append(f"{cid}: 抛了裸 {forbidden}，调用方无法区分业务失败与崩溃")

    events = runner.events
    decisions = [event.decision for event in events]
    if "trace_decisions" in expect and decisions != expect["trace_decisions"]:
        problems.append(f"{cid}: 轨迹 {decisions} != 预期 {expect['trace_decisions']}")

    last_reason = events[-1].reason if events else ""
    for needle in expect.get("reason_contains", []):
        if needle not in last_reason:
            problems.append(f"{cid}: reason 缺 {needle!r}，实际 {last_reason!r}")

    if expect.get("validated_args_is_null") and events and events[-1].validated_args is not None:
        problems.append(f"{cid}: validated_args 应为 None")

    if "principal_tags_unchanged" in expect:
        actual = list(events[-1].principal_tags) if events else None
        if actual != expect["principal_tags_unchanged"]:
            problems.append(f"{cid}: principal_tags 被改成 {actual}，身份不允许从参数来")

    if "summary_available" in expect:
        available = sorted(events[-1].summary.get("available", [])) if events else []
        if available != expect["summary_available"]:
            problems.append(
                f"{cid}: summary.available {available} != {expect['summary_available']}"
            )

    if "capped_call_index" in expect:
        if not events or events[-1].call_index != expect["capped_call_index"]:
            problems.append(f"{cid}: capped 的 call_index 不符")

    effects = expect.get("side_effects", {})
    if "retrieve_calls" in effects and retrieve_calls["n"] != effects["retrieve_calls"]:
        problems.append(
            f"{cid}: retrieve 调用 {retrieve_calls['n']} 次，预期 "
            f"{effects['retrieve_calls']} 次 —— 拒绝之后不能有副作用"
        )
    if "generator_calls" in effects and generator.complete.call_count != effects["generator_calls"]:
        problems.append(
            f"{cid}: 生成模型调用 {generator.complete.call_count} 次，"
            f"预期 {effects['generator_calls']} 次"
        )

    return problems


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
        if case["category"] not in MECHANISM_CATEGORIES:
            skipped.append(case["id"])
            continue
        problems = run_mechanism_case(case)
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
