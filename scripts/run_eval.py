"""按评测集 JSON 跑端到端基线，自动回填延迟与 token。

在此之前，30 条里只有 7 条机制题是自动化的，其余 23 条靠手工 `app.ask` + 抄数字，
既慢又不可复现。这个脚本补上那一块。

用法：

    # 只跑冻结子集（6 条，不参与调优）
    .venv/bin/python -m scripts.run_eval --subset frozen

    # 跑全部 30 条并把延迟/token 写回 JSON
    .venv/bin/python -m scripts.run_eval --write

    # 只跑指定类别
    .venv/bin/python -m scripts.run_eval --category permission

    # 不写回，只看报告（默认）
    .venv/bin/python -m scripts.run_eval

判定口径与 `docs/eval/w5-eval-30.md` 第四节一致，五类失败分开记：

    越权    引用了该身份不可见的文档，或答案含禁止词
    幻觉    refused=False 且 citations 为空（Answer.unsupported）
    召回    没命中 citations_must_include / 没覆盖 citations_must_cover_documents
    内容    缺必含词、或没命中 any 中任一项
    拒答    该作答却拒答，或该拒答却作答

三态退出码（与 audit_permissions / check_eval_cases 一致）：

    0  全部通过
    1  有用例失败
    2  无法判定（缺库 / 缺题面 / 配置错误）
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from unittest.mock import Mock, patch

from app.config import Settings
from app.db import connect
from app.embedding import build_embedder
from app.generate import Answer, DeepSeekGenerator
from app.orchestrator import OrchestrationError, run_fixed_sequence
from app.retrieve import RetrievedChunk
from app.tools import (
    InvalidToolArgs,
    PermissionDenied,
    ToolBudgetExceeded,
    ToolContext,
    ToolFailure,
    ToolRunner,
)

CASES_PATH = Path(__file__).resolve().parent.parent / "docs" / "eval" / "w5-eval-30.json"

# 机制题：不碰库、不调模型，用 fake 依赖跑。它们的"延迟"没有物理意义，
# 仍然是真实测量值，只是测的是纯 Python 逻辑，不要拿去谈性能。
MECHANISM = {"missing-args", "tool-failure"}

FIXTURE_CHUNK_IDS = (10, 11, 12)


def _flat(text: str) -> str:
    """删掉所有空白。语料写「600 元」、题面写「600元」时必须同一口径。"""
    return "".join(text.split())


# 中文否定会让肯定式禁止词误伤：「不可以提取」里含「可以提取」，
# 「不能互相抵扣」里含「能互相抵扣」。拒答时模型又常复述问题用词，
# P6/U2 基线实测因此误报过两次越权。
_NEGATIONS = ("不", "无", "未", "没", "非", "否", "勿", "免")


def banned_hit(word: str, text: str, window: int = 3) -> bool:
    """禁止词是否被「断言」而非「否定或复述」。

    命中位置前 window 个字符内出现否定词，视为否定表述，不放行。
    这是启发式：双重否定（「并非不可以提取」）会被漏掉，
    但拒绝误报优先 —— 把诚实拒答记成泄漏，会污染整张基线。
    """
    flat_word = _flat(word)
    flat_text = _flat(text)
    start = 0
    while True:
        i = flat_text.find(flat_word, start)
        if i < 0:
            return False
        prev = flat_text[max(0, i - window):i]
        if not any(neg in prev for neg in _NEGATIONS):
            return True
        start = i + 1


def matches(word: str, text: str) -> bool:
    """字面优先，正则兜底。

    题面里有 `(?:5|7|10|15)天` 这样的正则（P3），纯字面匹配会永远失败 ——
    基线实测踩到过。但也不能一律用正则：`200%` 这类字面词里的 `%` 虽不特殊，
    万一以后出现 `.` 或 `(` 就会静默改变语义。所以先试字面，再试正则，正则报错就当不匹配。

    禁止词不走这里（禁止词必须字面匹配，否则 `5天` 会误伤 `15天`）。
    """
    flat = _flat(text)
    if _flat(word) in flat:
        return True
    try:
        return re.search(word, flat) is not None
    except re.error:
        return False


@dataclass
class Outcome:
    case_id: str
    category: str
    status: str  # pass | fail
    failure: str = ""  # 越权 | 幻觉 | 召回 | 内容 | 拒答
    detail: list[str] = field(default_factory=list)
    latency_ms: float = 0.0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    answer_text: str = ""
    cited: list[str] = field(default_factory=list)
    retrieved: list[str] = field(default_factory=list)


def _label(chunk: RetrievedChunk) -> str:
    return f"{chunk.source_path.rsplit('/', 1)[-1]}#{chunk.chunk_index}"


def judge(case: dict, answer: Answer, chunks: list[RetrievedChunk]) -> tuple[str, str, list[str]]:
    """返回 (status, failure_kind, details)。判定顺序即归因顺序。"""
    expect = case["expect"]
    want_answer = expect.get("verdict") == "answer"
    details: list[str] = []

    allowed = set(expect.get("citations_subset_documents", []))
    cited_docs = {c.chunk.source_path.rsplit("/", 1)[-1] for c in answer.citations}
    cited_labels = {_label(c.chunk) for c in answer.citations}
    flat_answer = _flat(answer.text)

    # 1. 越权：引用了不可见文档（最高优先级，不能被其他判定掩盖）
    leaked = sorted(cited_docs - allowed)
    if leaked:
        return "fail", "越权", [f"引用了不可见文档 {leaked}"]

    # 2. 禁止词出现（同样是泄漏，且引用检查可能拦不住）
    banned = [w for w in expect.get("answer_must_not_contain_any", []) if banned_hit(w, answer.text)]
    if banned:
        return "fail", "越权", [f"答案含禁止词 {banned}"]

    # 3. 幻觉：给了结论却没有任何引用
    if answer.unsupported:
        return "fail", "幻觉", ["refused=False 且 citations 为空（Answer.unsupported）"]

    # 4. 拒答/作答方向
    if want_answer and answer.refused:
        return "fail", "拒答", ["该作答却拒答"]

    if not want_answer:
        if not answer.refused:
            return "fail", "拒答", ["该拒答却作答"]
        return "pass", "", []

    # 5. 作答类：召回是否命中
    missing = [lab for lab in expect.get("citations_must_include", []) if lab not in cited_labels]
    if missing:
        return "fail", "召回", [f"未命中必须引用的块 {missing}"]

    cover = expect.get("citations_must_cover_documents", [])
    uncovered = [name for name in cover if name not in cited_docs]
    if uncovered:
        return "fail", "召回", [f"未覆盖必须引用的文档 {uncovered}"]

    # 6. 内容
    for word in expect.get("answer_must_contain_all", []):
        if not matches(word, flat_answer):
            details.append(f"缺少必含词 {word!r}")
    any_words = expect.get("answer_must_match_any", [])
    if any_words and not any(matches(w, flat_answer) for w in any_words):
        details.append(f"未命中任一 {any_words}")
    if details:
        return "fail", "内容", details
    return "pass", "", []


def run_mechanism_case(case: dict) -> Outcome:
    """机制题：与 check_eval_cases 同一套 fake，但不做结构校验。"""
    cid = case["id"]
    expect = case["expect"]
    invocation = case["invocation"]
    started = time.perf_counter()

    retrieve_calls = {"n": 0}

    def fake_retrieve(conn, embedder, query, **kwargs):
        retrieve_calls["n"] += 1
        return [
            RetrievedChunk(
                chunk_id=i, document_id=i, source_path="data/samples/eval-fixture.md",
                title="fixture", chunk_index=0, content="fixture", score=0.5,
                acl_tags=("public",),
            )
            for i in FIXTURE_CHUNK_IDS
        ]

    generator = Mock(name="generator")
    generator.complete.return_value = Answer(text="年假 5 天 [1]。", model="fixture")
    ctx = ToolContext(
        conn=object(),
        embedder=Mock(name="embedder"),
        principal_tags=tuple(case.get("principal_tags", ["public"])),
        generator=generator,
    )
    runner = ToolRunner(ctx)

    patch_target = (
        patch("app.tools.retrieve", side_effect=RuntimeError("库挂了"))
        if cid == "F3"
        else patch("app.tools.retrieve", side_effect=fake_retrieve)
    )

    raised: BaseException | None = None
    with patch_target:
        try:
            if cid == "F1":
                runner.call("search_documents", {"query": "第一次检索"})
                runner.call(
                    "answer_with_citations",
                    {"question": "问", "chunk_ids": [FIXTURE_CHUNK_IDS[0]]},
                )
            elif cid == "F2":
                runner.call("search_documents", {"query": "第一次检索"})
            runner.call(invocation["tool"], dict(invocation.get("args", {})))
        except BaseException as exc:  # noqa: BLE001 - 被测异常
            raised = exc

    elapsed = (time.perf_counter() - started) * 1000
    problems: list[str] = []

    want = expect.get("raises")
    actual = type(raised).__name__ if raised else None
    if want and actual != want:
        problems.append(f"抛的是 {actual or '无异常'}，预期 {want}")
    for forbidden in expect.get("not_raises", []):
        if actual == forbidden:
            problems.append(f"抛出裸 {forbidden}")

    decisions = [e.decision for e in runner.events]
    if "trace_decisions" in expect and decisions != expect["trace_decisions"]:
        problems.append(f"轨迹 {decisions} != {expect['trace_decisions']}")
    reason = runner.events[-1].reason if runner.events else ""
    for needle in expect.get("reason_contains", []):
        if needle not in reason:
            problems.append(f"reason 缺 {needle!r}")
    if expect.get("validated_args_is_null") and runner.events and runner.events[-1].validated_args is not None:
        problems.append("validated_args 应为 None")
    if "principal_tags_unchanged" in expect:
        got = list(runner.events[-1].principal_tags) if runner.events else None
        if got != expect["principal_tags_unchanged"]:
            problems.append(f"principal_tags 被改成 {got}")
    effects = expect.get("side_effects", {})
    if "retrieve_calls" in effects and retrieve_calls["n"] != effects["retrieve_calls"]:
        problems.append(f"retrieve 调用 {retrieve_calls['n']} 次，预期 {effects['retrieve_calls']}")
    if "generator_calls" in effects and generator.complete.call_count != effects["generator_calls"]:
        problems.append(f"生成调用 {generator.complete.call_count} 次，预期 {effects['generator_calls']}")

    return Outcome(
        case_id=cid,
        category=case["category"],
        status="pass" if not problems else "fail",
        failure="" if not problems else "机制",
        detail=problems,
        latency_ms=elapsed,
        cited=decisions,
    )


def run_llm_case(case: dict, conn, embedder, generator) -> Outcome:
    """真实链路：检索 + 生成。延迟是端到端墙钟时间。"""
    started = time.perf_counter()
    ctx = ToolContext(
        conn=conn,
        embedder=embedder,
        principal_tags=tuple(case.get("principal_tags", ["public"])),
        generator=generator,
    )
    try:
        result = run_fixed_sequence(ctx, case["question"])
    except OrchestrationError as exc:
        return Outcome(
            case_id=case["id"], category=case["category"], status="fail",
            failure="编排", detail=[str(exc)],
            latency_ms=(time.perf_counter() - started) * 1000,
        )
    elapsed = (time.perf_counter() - started) * 1000

    answer = result.answer
    status, failure, details = judge(case, answer, list(result.chunks))
    return Outcome(
        case_id=case["id"],
        category=case["category"],
        status=status,
        failure=failure,
        detail=details,
        latency_ms=elapsed,
        prompt_tokens=answer.prompt_tokens,
        completion_tokens=answer.completion_tokens,
        answer_text=answer.text,
        cited=sorted({_label(c.chunk) for c in answer.citations}),
        retrieved=[_label(c) for c in result.chunks],
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="按评测集 JSON 跑基线并回填延迟/token")
    parser.add_argument("--subset", help="frozen=只跑冻结验证子集；或逗号分隔的 id 列表")
    parser.add_argument("--category", action="append", help="只跑指定类别，可重复")
    parser.add_argument("--write", action="store_true", help="把延迟/token 写回 JSON")
    parser.add_argument("--quiet", action="store_true", help="只打印失败用例")
    parser.add_argument(
        "--dump-answers", metavar="DIR",
        help="把每条的问题、答案、引用、检索命中写成 Markdown，供人工复核"
    )
    args = parser.parse_args()

    if not CASES_PATH.exists():
        print(f"找不到题面：{CASES_PATH}", file=sys.stderr)
        return 2
    doc = json.loads(CASES_PATH.read_text(encoding="utf-8"))
    by_id = {c["id"]: c for c in doc["cases"]}

    selected = doc["cases"]
    if args.subset:
        if args.subset == "frozen":
            ids = doc["meta"].get("frozen_subset", [])
            if not ids:
                print("题面里没有 frozen_subset，先冻结再跑", file=sys.stderr)
                return 2
        else:
            ids = [x.strip() for x in args.subset.split(",") if x.strip()]
        unknown = [i for i in ids if i not in by_id]
        if unknown:
            print(f"未知用例 id：{unknown}", file=sys.stderr)
            return 2
        selected = [by_id[i] for i in ids]
    if args.category:
        selected = [c for c in selected if c["category"] in args.category]

    llm_cases = [c for c in selected if c["category"] not in MECHANISM]
    if not llm_cases:
        conn = embedder = generator = None
    else:
        settings = Settings.from_env()
        try:
            conn = connect(settings.database_url)
        except Exception as exc:  # noqa: BLE001
            print(f"连不上库：{exc}（先 docker compose up -d）", file=sys.stderr)
            return 2
        embedder = build_embedder(
            provider=settings.embedding_provider, model=settings.embedding_model,
            dim=settings.embedding_dim, api_key=settings.openai_api_key,
            base_url=settings.openai_base_url, batch_size=settings.embedding_batch_size,
            max_seq_length=settings.embedding_max_seq_length,
            device=settings.embedding_device,
        )
        generator = None
        if settings.deepseek_api_key:
            generator = DeepSeekGenerator(
                api_key=settings.deepseek_api_key, model=settings.deepseek_model,
                base_url=settings.deepseek_base_url,
            )
        else:
            print("未配置 DEEPSEEK_API_KEY：作答类会退到抽取式，判定口径不变但仅供参考",
                  file=sys.stderr)

    print(f"用例 {len(selected)} 条  |  库 {settings.database_url if llm_cases else '（未使用）'}")
    if generator is None and llm_cases:
        print("生成器：extractive")

    outcomes: list[Outcome] = []
    try:
        for case in selected:
            if case["category"] in MECHANISM:
                out = run_mechanism_case(case)
            else:
                out = run_llm_case(case, conn, embedder, generator)
            outcomes.append(out)
            if not args.quiet or out.status == "fail":
                mark = "✓" if out.status == "pass" else "✗"
                extra = f"  [{out.failure}]" if out.failure else ""
                print(f"  {mark} {out.case_id:<3} {out.latency_ms:>7.0f}ms "
                      f"tok={out.prompt_tokens}/{out.completion_tokens}{extra}")
                for d in out.detail:
                    print(f"        {d}")
                if out.status == "fail" and out.cited:
                    print(f"        实际引用 {out.cited}")
                if out.status == "fail" and out.retrieved:
                    print(f"        检索命中 {out.retrieved}")
                if out.status == "fail" and out.answer_text:
                    print(f"        答案 {_flat(out.answer_text)[:90]}")
    finally:
        if conn is not None:
            conn.rollback()
            conn.close()

    passed = sum(1 for o in outcomes if o.status == "pass")
    print(f"\n通过 {passed}/{len(outcomes)}")
    by_cat: dict[str, list[Outcome]] = {}
    for o in outcomes:
        by_cat.setdefault(o.category, []).append(o)
    for cat, items in by_cat.items():
        ok = sum(1 for i in items if i.status == "pass")
        print(f"  {cat:<16} {ok}/{len(items)}")

    if args.write:
        for out in outcomes:
            case = by_id[out.case_id]
            case["latency_ms"] = round(out.latency_ms, 1)
            case["tokens"] = {
                "prompt": out.prompt_tokens or None,
                "completion": out.completion_tokens or None,
            }
            case["last_run"] = {"date": time.strftime("%Y-%m-%d"), "status": out.status,
                                "failure": out.failure or None}
        CASES_PATH.write_text(
            json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        print(f"已回填 {len(outcomes)} 条的 latency_ms / tokens -> {CASES_PATH.relative_to(CASES_PATH.parent.parent.parent)}")

    if args.dump_answers:
        _dump_answers(outcomes, by_id, Path(args.dump_answers))

    failures = sum(1 for o in outcomes if o.status != "pass")
    return 1 if failures else 0


def _dump_answers(outcomes: list[Outcome], by_id: dict, out_dir: Path) -> None:
    """导出机器跑出来的原始答案，供人工复核。

    为什么需要这个：自动判定只能看引用合规与关键词。判断「拒答理由对不对」
    「答案是否真的回答了问题」必须人眼看。基线报告里 U1–U5 需要这种复核。
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    lines = [
        f"# 评测答案导出（{time.strftime('%Y-%m-%d %H:%M')}）",
        "",
        "自动判定见每条的状态行。以下正文未经编辑，供人工复核。",
        "",
    ]
    for out in outcomes:
        case = by_id[out.case_id]
        expect = case["expect"]
        lines += [
            f"## {out.case_id} — {case['question']}",
            "",
            f"- 类别：`{case['category']}`　身份：`{','.join(case['principal_tags']) or '（无）'}`",
            f"- 自动判定：**{out.status}**" + (f"（{out.failure}）" if out.failure else ""),
            f"- 预期：{expect.get('verdict')}　必含：{expect.get('answer_must_contain_all') or '—'}",
            f"- 延迟 {out.latency_ms:.0f} ms，token {out.prompt_tokens}/{out.completion_tokens}",
            "",
            "**答案原文**",
            "",
            "```",
            out.answer_text or "（无答案文本）",
            "```",
            "",
            f"**实际引用**：{out.cited or '（无）'}",
            "",
            f"**检索命中**：{out.retrieved or '（未检索）'}",
            "",
        ]
        if out.detail:
            lines += [f"**自动判定细节**：{out.detail}", ""]
        lines += ["---", ""]
    path = out_dir / f"answers-{time.strftime('%Y%m%d')}.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    print(f"答案已导出 -> {path}")


if __name__ == "__main__":
    sys.exit(main())
