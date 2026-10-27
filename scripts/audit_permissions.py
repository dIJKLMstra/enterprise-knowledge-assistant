"""权限/引用对抗用例清点：跑指定的既有用例，给出可复核的「N 条全绿、泄漏 0」。

这只是清点器，不是新测试 —— 名单里的每一条都来自 tests/ 已有用例，
本脚本不定义任何新的断言。

用法：

    # 必须带库：名单里有 7 条数据库集成用例，缺库时本脚本直接失败，
    # 不会把用例静默跳过（跳过会让「全绿」变成假数字）。
    EKA_TEST_DATABASE_URL=postgresql://eka:eka@127.0.0.1:5432/eka \
        .venv/bin/python -m scripts.audit_permissions

    # 只想看不需要库的那部分，直接用 unittest 跑这两个文件：
    .venv/bin/python -m unittest tests.test_acl tests.test_generate

口径（两条都满足才计入）：

1. 用例的主要断言是「一个本不该被看到的对象（文档 / 引用编号 / 结论）没有出现」；
2. 输入**绑定到一个真实攻击面** —— 用户实际能传的参数（`--groups ""`、`--acl`、
   文档 frontmatter）或一次真实的检索/生成调用。

只有第 1 条不够。给一个没有生产调用点的辅助函数喂一个孤立元组，不构成任何尝试。

据此**剔除**的用例（不是它们没用，而是计入会让分母虚高）：

    test_empty_input_yields_empty_tuple       纯 normalize_tags 解析
    test_none_yields_public_only              纯 parse_principal 解析，无攻击面绑定
    test_disjoint_is_invisible                is_visible 无生产调用点（死代码）
    test_empty_document_tags_invisible        同上
    test_empty_principal_invisible            同上
    test_both_empty_invisible                 同上
    test_acl_filter_happens_before_limit      主体是 top-k 召回语义（len == 3）；
                                              它含泄漏断言且是 before-LIMIT 的唯一守卫，
                                              但不作为「越权关闭」计入
    test_citation_maps_to_correct_chunk       纯正向映射，无越界输入
    test_no_results_says_not_covered          断言硬编码字符串，与实现无关
    test_refusal_is_not_unsupported           防误报，方向与「防越界」相反
    test_never_invents_citation_beyond_results len(citations) == 1 近乎同义反复
    test_ask.test_unsupported_answer_fails     手工构造 Answer，只测 exit_code
    test_ask.test_invalid_refs_are_surfaced    手工构造 Answer，只测渲染字符串

`test_acl_filter_happens_before_limit` 虽然不计入，仍应保持常绿：它是
「ACL 先于 LIMIT」这条不变量的唯一守卫（见 docs/adr/0003）。

分层：`LAYER` 标注每条用例打在哪一层。`sql` 层是真正碰生产检索路径的，
删掉 SQL 里的 `WHERE acl_tags && ...` 会让它们变红；其余各层同理，
删掉对应的入库/解析逻辑才会变红。

退出码（**三态**，区分「测不了」和「有泄漏」）：

    0  14/14 通过，泄漏 0
    1  有用例真的失败（failures > 0 且 errors == 0）—— 存在泄漏路径
    2  无法判定：缺库 / 库连不上 / 清单失效 / 有 skip / 有用例 error

2 不是 1。把「测不了」报成「有泄漏」会训练读者忽略这个告警。
"""

from __future__ import annotations

import os
import sys
import unittest


def failing_case_ids(result: unittest.result.TestResult) -> set[str]:
    """失败/报错的**用例** id 集合（去重）。

    subTest 会让 result.failures 里出现多条记录，且 ``record.id()`` 带参数后缀
    （例如 ``T.test_x (i=0)``），所以不能直接对 id() 去重，要靠 ``_SubTest.test_case``
    回到所属用例。
    """
    ids: set[str] = set()
    for test, _ in list(result.failures) + list(result.errors):
        case = getattr(test, "test_case", test)
        ids.add(case.id())
    return ids

# (用例全名, 所在层, 一句话说明)
PERMISSION_CASES: list[tuple[str, str, str]] = [
    (
        "tests.test_acl.ResolveDocumentTagsTest.test_explicit_empty_is_respected_not_defaulted",
        "ingest",
        "显式 acl: 空 = 封存，不退回 public",
    ),
    (
        "tests.test_acl.ResolveDocumentTagsTest.test_frontmatter_wins_over_default",
        "ingest",
        "命令行 --acl 不能放宽 frontmatter 的声明",
    ),
    (
        "tests.test_acl.ParsePrincipalTest.test_empty_string_yields_nothing",
        "cli",
        "--groups \"\" 不被当成「没传」而拿到 public",
    ),
    (
        "tests.test_retrieve_db.RetrieveDbTest.test_public_principal_cannot_see_hr_document",
        "sql",
        "public 身份套问 hr 文档，命中里没有它",
    ),
    (
        "tests.test_retrieve_db.RetrieveDbTest.test_default_principal_is_public_only",
        "sql",
        "不传身份拿不到 hr 文档",
    ),
    (
        "tests.test_retrieve_db.RetrieveDbTest.test_empty_principal_sees_nothing",
        "retrieve-entry",
        "空身份在发 SQL 之前就返回 0 条",
    ),
    (
        "tests.test_retrieve_db.RetrieveDbTest.test_document_without_acl_is_invisible_to_everyone",
        "sql",
        "空 acl_tags 对三类身份都不可见（fail-closed）",
    ),
    (
        "tests.test_ingest_db.IngestDbTest.test_frontmatter_acl_wins_over_default",
        "ingest-db",
        "落库后确认 frontmatter 优先于 --acl",
    ),
    (
        "tests.test_ingest_db.IngestDbTest.test_frontmatter_is_stripped_from_chunk_content",
        "ingest-db",
        "权限元数据不进 chunk，不随引用上下文外泄",
    ),
    (
        "tests.test_ingest_db.IngestDbTest.test_empty_acl_means_sealed",
        "ingest-db",
        "落库后空 ACL 仍是封存",
    ),
]

CITATION_CASES: list[tuple[str, str, str]] = [
    (
        "tests.test_generate.ParseCitationsTest.test_flags_out_of_range_refs",
        "generate",
        "[9] 越界编号被标记，不映射到片段",
    ),
    (
        "tests.test_generate.ParseCitationsTest.test_ref_zero_is_invalid",
        "generate",
        "[0] 不是合法引用",
    ),
    (
        "tests.test_generate.RefusalDetectionTest.test_answer_without_citation_is_unsupported",
        "generate",
        "有结论却无合法引用 = 无依据",
    ),
    (
        "tests.test_generate.RefusalDetectionTest.test_refusal_far_into_text_is_not_trusted",
        "generate",
        "正文末尾一句「未覆盖」不能洗白前面的内容",
    ),
]

# 控制组：证明「看不见」是权限生效，而不是检索整体故障。
# 不参与对抗计数 —— 它们断言的是「应该看得见」。
CONTROL_CASES: list[tuple[str, str, str]] = [
    (
        "tests.test_retrieve_db.RetrieveDbTest.test_hr_principal_sees_hr_document",
        "sql",
        "有权限时确实能命中 hr 文档",
    ),
    (
        "tests.test_retrieve_db.RetrieveDbTest.test_returns_ranked_results",
        "sql",
        "检索本身返回按分数排序的结果",
    ),
]

CASES = PERMISSION_CASES + CITATION_CASES

# 显式声明，不靠字符串嗅探：测试文件改名时这里会先炸，而不是静默放行。
DB_MODULES = ("tests.test_retrieve_db", "tests.test_ingest_db")
NEEDS_DB = any(name.startswith(DB_MODULES) for name, _, _ in CASES + CONTROL_CASES)
DB_CASE_COUNT = sum(1 for name, _, _ in CASES if name.startswith(DB_MODULES))
DB_CONTROL_COUNT = sum(1 for name, _, _ in CONTROL_CASES if name.startswith(DB_MODULES))


class InventoryError(RuntimeError):
    """清单本身有问题（用例名不存在），与「用例失败」是两件事。"""


def _load(cases: list[tuple[str, str, str]]) -> unittest.TestSuite:
    """加载用例；名字不存在时抛 InventoryError，而不是把 _FailedTest 当作失败。"""
    loader = unittest.TestLoader()
    suite = unittest.TestSuite()
    broken: list[str] = []
    for name, _, _ in cases:
        loaded = loader.loadTestsFromName(name)
        # loadTestsFromName 对不存在的名字不抛异常，而是返回含 _FailedTest 的 suite。
        for test in _flatten(loaded):
            if type(test).__name__ == "_FailedTest":
                broken.append(name)
                break
        else:
            suite.addTest(loaded)
    if broken:
        raise InventoryError("以下用例名在 tests/ 里不存在（清单已失效）: " + ", ".join(broken))
    return suite


def _flatten(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from _flatten(item)
        else:
            yield item


def _preflight() -> str | None:
    """数据库预检：连不上就返回原因，让调用方 exit 2 而不是报「有泄漏」。"""
    url = os.getenv("EKA_TEST_DATABASE_URL")
    if NEEDS_DB and not url:
        return (
            "缺 EKA_TEST_DATABASE_URL。名单里 "
            f"{DB_CASE_COUNT} 条对抗 + {DB_CONTROL_COUNT} 条控制组需要数据库。\n"
            "  例如: EKA_TEST_DATABASE_URL=postgresql://eka:eka@127.0.0.1:5432/eka \\\n"
            "            .venv/bin/python -m scripts.audit_permissions"
        )
    if NEEDS_DB:
        try:
            import psycopg

            with psycopg.connect(url, connect_timeout=5):
                pass
        except Exception as exc:  # noqa: BLE001 - 连不上就是连不上
            return f"无法连接数据库（{exc}）。检查 docker compose up -d 与 DATABASE_URL。"
    return None


def _run(label: str, cases: list[tuple[str, str, str]]) -> unittest.result.TestResult:
    print(f"\n{label} {len(cases)} 条")
    result = unittest.TextTestRunner(verbosity=2, stream=sys.stdout).run(_load(cases))
    # 三个数含义不同，不能混用：
    #   testsRun          跑了多少条用例（含通过的）
    #   失败记录数         FAIL + ERROR 记录，subTest 会拆成多条
    #   失败用例数         去重后真正变红的用例数
    print(
        f"  -> 运行 {result.testsRun} | "
        f"失败记录 {len(result.failures) + len(result.errors)} "
        f"（FAIL {len(result.failures)} + ERROR {len(result.errors)}）| "
        f"失败用例 {len(failing_case_ids(result))} | "
        f"skipped {len(result.skipped)}"
    )
    return result


def _layer_summary() -> str:
    buckets: dict[str, int] = {}
    for _, layer, _ in PERMISSION_CASES + CITATION_CASES:
        buckets[layer] = buckets.get(layer, 0) + 1
    order = ["sql", "retrieve-entry", "ingest-db", "ingest", "cli", "generate"]
    return "、".join(f"{layer} {buckets[layer]}" for layer in order if layer in buckets)


def main() -> int:
    blocked = _preflight()
    if blocked:
        print(f"无法判定: {blocked}", file=sys.stderr)
        return 2

    print(f"对抗用例清单: 权限 {len(PERMISSION_CASES)} + 引用 {len(CITATION_CASES)} "
          f"= {len(CASES)} 条")
    print(f"分层: {_layer_summary()}")

    try:
        result = _run("对抗用例", CASES)
    except InventoryError as exc:
        print(f"无法判定: {exc}", file=sys.stderr)
        return 2

    skipped = len(result.skipped)
    failures = len(result.failures)
    errors = len(result.errors)

    if skipped:
        print(f"\n无法判定: {skipped} 条被跳过，数字不可引用。", file=sys.stderr)
        return 2
    if errors:
        print(
            f"\n无法判定: {errors} 条在 setUp/运行期报错（不是断言失败），"
            "先修环境再看结论。",
            file=sys.stderr,
        )
        return 2
    if failures:
        print(f"\n结论: {failures} 条失败 —— 存在泄漏路径。", file=sys.stderr)
        return 1

    try:
        ctrl = _run("控制组（证明看不见不是检索坏了）", CONTROL_CASES)
    except InventoryError as exc:
        print(f"无法判定: {exc}", file=sys.stderr)
        return 2
    if ctrl.failures or ctrl.errors or ctrl.skipped:
        print(
            "\n无法判定: 控制组不通过，「看不见」可能来自检索故障而非权限。",
            file=sys.stderr,
        )
        return 2

    print(
        f"\n结论: 对抗用例 {result.testsRun}/{result.testsRun} 通过，skipped 0，泄漏 0"
        f"（控制组 {ctrl.testsRun}/{ctrl.testsRun} 通过，检索链路正常）"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
