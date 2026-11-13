"""服务端身份解析。

这一层是「不再自报身份」的全部依据，所以测得细一点：配置解析、凭据形态、
以及最重要的 —— 身份只能从凭据来。
"""

from __future__ import annotations

import unittest

from app.identity import (
    IdentityError,
    Principal,
    parse_principals_env,
    resolve,
)


class ParseEnvTest(unittest.TestCase):
    def test_basic(self):
        table = parse_principals_env("tok-a=public,hr;tok-b=finance")
        self.assertEqual(table["tok-a"].tags, ("public", "hr"))
        self.assertEqual(table["tok-b"].tags, ("finance",))

    def test_empty_env_means_no_principals(self):
        # 空表 = fail-closed：服务起来但谁都进不来，而不是默认放行。
        self.assertEqual(parse_principals_env(None), {})
        self.assertEqual(parse_principals_env("   "), {})

    def test_tags_are_normalized(self):
        table = parse_principals_env("tok= Public , HR ")
        self.assertEqual(table["tok"].tags, ("public", "hr"))

    def test_missing_equals_is_rejected(self):
        # 配置写错要立刻炸，不能让畸形条目静默变成某个身份
        with self.assertRaises(IdentityError):
            parse_principals_env("tok-a")

    def test_empty_token_is_rejected(self):
        with self.assertRaises(IdentityError):
            parse_principals_env("=public")

    def test_duplicate_token_is_rejected(self):
        with self.assertRaises(IdentityError):
            parse_principals_env("tok=public;tok=finance")

    def test_name_does_not_leak_full_token(self):
        table = parse_principals_env("super-secret-token=public")
        self.assertNotIn("super-secret-token", table["super-secret-token"].name)


class ResolveTest(unittest.TestCase):
    def setUp(self):
        self.table = parse_principals_env("tok-a=public,hr;tok-b=finance")

    def test_valid_bearer(self):
        p = resolve("Bearer tok-a", self.table)
        self.assertEqual(p.tags, ("public", "hr"))

    def test_scheme_is_case_insensitive(self):
        self.assertEqual(resolve("bearer tok-a", self.table).tags, ("public", "hr"))

    def test_missing_header(self):
        with self.assertRaises(IdentityError):
            resolve(None, self.table)

    def test_wrong_scheme(self):
        with self.assertRaises(IdentityError):
            resolve("Basic tok-a", self.table)

    def test_empty_token(self):
        with self.assertRaises(IdentityError):
            resolve("Bearer ", self.table)

    def test_unknown_token(self):
        with self.assertRaises(IdentityError):
            resolve("Bearer nope", self.table)

    def test_empty_table_rejects_everything(self):
        # 没配置身份表时不能「放行所有人」，要全拒
        with self.assertRaises(IdentityError):
            resolve("Bearer anything", {})

    def test_identity_comes_only_from_credential(self):
        """同一个 token 无论怎么加空格都解析成同一身份，且不受其他输入影响。"""
        a = resolve("Bearer tok-a", self.table)
        b = resolve("Bearer   tok-a  ", self.table)
        self.assertEqual(a.tags, b.tags)

    def test_no_business_parameters_accepted(self):
        """resolve 的签名里没有 tags/groups，调用方无处塞身份。

        用内省断言，防止有人为了「方便」加一个可选参数。
        """
        import inspect

        params = set(inspect.signature(resolve).parameters)
        self.assertEqual(params, {"authorization", "table"})


class PrincipalTest(unittest.TestCase):
    def test_tags_normalized_on_construction(self):
        self.assertEqual(Principal(name="x", tags=[" HR ", "Public"]).tags, ("hr", "public"))

    def test_empty_tags_allowed_and_means_nothing_visible(self):
        # 与 retieve/工具层一致：空元组 = 什么都看不到，不是「看见全部」
        self.assertEqual(Principal(name="x", tags=()).tags, ())


class CredentialBoundaryRegressionTest(unittest.TestCase):
    def test_non_ascii_configuration_is_rejected(self):
        with self.assertRaises(IdentityError):
            parse_principals_env('非ASCII=public')

    def test_same_prefix_tokens_have_distinct_credential_ids(self):
        table = parse_principals_env('same-alice=public;same-bob=public')
        self.assertEqual(table['same-alice'].name, table['same-bob'].name)
        self.assertNotEqual(table['same-alice'].credential_id, table['same-bob'].credential_id)


if __name__ == "__main__":
    unittest.main()
