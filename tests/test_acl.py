"""ACL 纯逻辑测试：解析、规范化、可见性判定。

这里的原则是「默认拒绝」，所以失败用例比成功用例更重要：
每一个模糊输入（空、None、未闭合、显式空）都应该落在「看不见」那一侧。
"""

from __future__ import annotations

import unittest

from app.acl import (
    DEFAULT_DOCUMENT_TAGS,
    DEFAULT_PRINCIPAL_TAGS,
    PUBLIC_TAG,
    FrontmatterError,
    is_visible,
    normalize_tags,
    parse_frontmatter,
    parse_principal,
    resolve_document_tags,
)


class NormalizeTagsTest(unittest.TestCase):
    def test_splits_and_trims(self):
        self.assertEqual(normalize_tags(" hr, finance "), ("hr", "finance"))

    def test_lowercases(self):
        self.assertEqual(normalize_tags("HR,Finance"), ("hr", "finance"))

    def test_deduplicates_preserving_order(self):
        self.assertEqual(normalize_tags("hr,finance,hr"), ("hr", "finance"))

    def test_accepts_fullwidth_comma(self):
        self.assertEqual(normalize_tags("hr，finance"), ("hr", "finance"))

    def test_drops_empty_segments(self):
        self.assertEqual(normalize_tags("hr,, ,finance,"), ("hr", "finance"))

    def test_empty_input_yields_empty_tuple(self):
        # 空元组 = 谁都看不见，这是有意的下限，不是「退回 public」
        self.assertEqual(normalize_tags(""), ())
        self.assertEqual(normalize_tags(None), ())
        self.assertEqual(normalize_tags("  "), ())

    def test_accepts_list_input(self):
        self.assertEqual(normalize_tags(["hr", " hr ", "finance"]), ("hr", "finance"))


class ParseFrontmatterTest(unittest.TestCase):
    def test_parses_flat_keys(self):
        meta, body = parse_frontmatter("---\nacl: hr, finance\ntitle: 制度\n---\n# 标题\n正文")
        self.assertEqual(meta["acl"], "hr, finance")
        self.assertEqual(meta["title"], "制度")
        self.assertTrue(body.startswith("# 标题"))

    def test_body_excludes_frontmatter(self):
        _, body = parse_frontmatter("---\nacl: hr\n---\n正文开始")
        self.assertEqual(body, "正文开始")

    def test_no_frontmatter_returns_original(self):
        text = "# 标题\n\n正文"
        meta, body = parse_frontmatter(text)
        self.assertEqual(meta, {})
        self.assertEqual(body, text)

    def test_unclosed_frontmatter_is_rejected(self):
        # 有 --- 开头但没闭合：fail-closed。退回“当普通正文”会让写了 acl: hr
        # 却漏掉收尾的文档静默变成 public（ADR 0004）。
        text = "---\nacl: hr\n# 标题\n正文"
        with self.assertRaises(FrontmatterError) as ctx:
            parse_frontmatter(text)
        self.assertIn("没有闭合", str(ctx.exception))

    def test_ignores_comment_and_blank_lines(self):
        meta, _ = parse_frontmatter("---\n# 注释\n\nacl: hr\n---\n正文")
        self.assertEqual(meta, {"acl": "hr"})

    def test_body_inside_frontmatter_block_is_rejected(self):
        # 块内出现正文行：说明这不是元数据，而是正文被误判（典型：开头用 --- 当水平线）。
        # 静默跳过该行会把整段正文吃掉。
        with self.assertRaises(FrontmatterError) as ctx:
            parse_frontmatter("---\nacl: hr\n不是键值对\n---\n正文")
        self.assertIn("不是 key: value", str(ctx.exception))

    def test_horizontal_rule_swallowing_prose_is_rejected(self):
        # 之前实测：以 --- 水平线开头、后文又有一条 ---，中间 10 行正文被当 frontmatter 吃掉
        text = (
            "---\n\n# 员工手册\n\n第一章 总则。\n\n"
            "薪酬保密条款：员工不得互相打探薪资。\n\n---\n\n# 附则\n\n自 2026 年起施行。"
        )
        with self.assertRaises(FrontmatterError):
            parse_frontmatter(text)

    def test_oversized_frontmatter_block_is_rejected(self):
        block = "\n".join(f"key{i}: value{i}" for i in range(30))
        with self.assertRaises(FrontmatterError) as ctx:
            parse_frontmatter(f"---\n{block}\n---\n正文")
        self.assertIn("上限", str(ctx.exception))

    def test_exactly_twenty_lines_is_allowed(self):
        # 边界值：20 行合法，21 行拒绝。改成 >= 会误杀合法元数据块。
        block = "\n".join(f"key{i}: value{i}" for i in range(20))
        meta, body = parse_frontmatter(f"---\n{block}\n---\n正文")
        self.assertEqual(len(meta), 20)
        self.assertEqual(body, "正文")

    def test_leading_blank_lines_do_not_disable_frontmatter(self):
        # 首行是空行时，之前会被当成「无 frontmatter」→ 默认 public，
        # 而 acl: hr 那一行进了正文。这是与本块要修的同一类 fail-open。
        meta, body = parse_frontmatter("\n---\nacl: hr\n---\n正文")
        self.assertEqual(meta, {"acl": "hr"})
        self.assertEqual(body, "正文")

    def test_bom_before_delimiter_is_stripped(self):
        meta, body = parse_frontmatter("\ufeff---\nacl: hr\n---\n正文")
        self.assertEqual(meta, {"acl": "hr"})
        self.assertEqual(body, "正文")

    def test_bom_after_leading_blank_lines(self):
        # BOM 可能出现在前导空行之后；只在 text[0] 剥一次会漏。
        meta, body = parse_frontmatter("\n\ufeff---\nacl: hr\n---\n正文")
        self.assertEqual(meta, {"acl": "hr"})
        self.assertEqual(body, "正文")

    def test_two_hyphens_is_rejected(self):
        # 少打一个连字符的笔误，与 ---- 同一判断：不猜。
        with self.assertRaises(FrontmatterError):
            parse_frontmatter("--\nacl: hr\n--\n正文")

    def test_four_hyphens_is_rejected(self):
        # ---- 是笔误还是分隔线？不猜。
        with self.assertRaises(FrontmatterError) as ctx:
            parse_frontmatter("----\nacl: hr\n----\n正文")
        self.assertIn("三个连字符", str(ctx.exception))

    def test_leading_whitespace_before_delimiter_is_still_frontmatter(self):
        # 首行是 `  ---` 时，用 text.startswith("---") 会判成「无 frontmatter」→
        # 默认 public，而 acl: 那一行进 chunk。这是同一类 fail-open。
        meta, body = parse_frontmatter("  ---\nacl: hr\n---\n正文")
        self.assertEqual(meta, {"acl": "hr"})
        self.assertEqual(body, "正文")

    def test_leading_whitespace_and_unclosed_is_rejected(self):
        with self.assertRaises(FrontmatterError):
            parse_frontmatter("  ---\nacl: hr\n正文")

    def test_empty_frontmatter_block(self):
        meta, body = parse_frontmatter("---\n---\n正文")
        self.assertEqual(meta, {})
        self.assertEqual(body, "正文")


class ResolveDocumentTagsTest(unittest.TestCase):
    def test_defaults_to_public(self):
        self.assertEqual(resolve_document_tags({}), DEFAULT_DOCUMENT_TAGS)
        self.assertEqual(DEFAULT_DOCUMENT_TAGS, (PUBLIC_TAG,))

    def test_frontmatter_wins_over_default(self):
        self.assertEqual(
            resolve_document_tags({"acl": "hr"}, default_tags=("public",)), ("hr",)
        )

    def test_explicit_empty_is_respected_not_defaulted(self):
        # 写了 acl: 但值为空 = 主动封存，不能悄悄退回 public
        self.assertEqual(resolve_document_tags({"acl": ""}), ())

    def test_cli_default_applies_without_frontmatter(self):
        self.assertEqual(resolve_document_tags({}, default_tags=("finance",)), ("finance",))


class ParsePrincipalTest(unittest.TestCase):
    def test_none_yields_public_only(self):
        self.assertEqual(parse_principal(None), DEFAULT_PRINCIPAL_TAGS)
        self.assertEqual(DEFAULT_PRINCIPAL_TAGS, (PUBLIC_TAG,))

    def test_explicit_groups(self):
        self.assertEqual(parse_principal("public,hr"), ("public", "hr"))

    def test_empty_string_yields_nothing(self):
        # 显式空身份不该被当成「没传」而拿到 public
        self.assertEqual(parse_principal(""), ())


class IsVisibleTest(unittest.TestCase):
    def test_overlap_is_visible(self):
        self.assertTrue(is_visible(("public",), ("public",)))
        self.assertTrue(is_visible(("hr", "finance"), ("public", "hr")))

    def test_disjoint_is_invisible(self):
        self.assertFalse(is_visible(("hr",), ("public",)))
        self.assertFalse(is_visible(("finance",), ("public", "hr")))

    def test_empty_document_tags_invisible(self):
        self.assertFalse(is_visible((), ("public",)))

    def test_empty_principal_invisible(self):
        self.assertFalse(is_visible(("public",), ()))

    def test_both_empty_invisible(self):
        self.assertFalse(is_visible((), ()))


if __name__ == "__main__":
    unittest.main()
