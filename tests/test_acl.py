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

    def test_unclosed_frontmatter_is_treated_as_text(self):
        # 有 --- 开头但没闭合：不能静默吞掉后半部分
        text = "---\nacl: hr\n# 标题\n正文"
        meta, body = parse_frontmatter(text)
        self.assertEqual(meta, {})
        self.assertEqual(body, text)

    def test_ignores_comment_and_blank_lines(self):
        meta, _ = parse_frontmatter("---\n# 注释\n\nacl: hr\n---\n正文")
        self.assertEqual(meta, {"acl": "hr"})

    def test_ignores_lines_without_colon(self):
        meta, _ = parse_frontmatter("---\nacl: hr\n不是键值对\n---\n正文")
        self.assertEqual(meta, {"acl": "hr"})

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
