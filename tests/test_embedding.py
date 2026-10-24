from __future__ import annotations

import math
import unittest

from app.embedding import FAKE_DIM, EmbeddingError, FakeEmbedder, build_embedder


def cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


class FakeEmbedderTest(unittest.TestCase):
    def setUp(self):
        self.embedder = FakeEmbedder(dim=256)

    def test_deterministic(self):
        text = "员工年假怎么计算"
        self.assertEqual(self.embedder.embed([text]), self.embedder.embed([text]))

    def test_dimension_and_normalization(self):
        vector = self.embedder.embed(["测试文本"])[0]
        self.assertEqual(len(vector), 256)
        self.assertAlmostEqual(math.sqrt(sum(v * v for v in vector)), 1.0, places=6)

    def test_similar_text_scores_higher_than_unrelated(self):
        base = "员工入职满一年后享有带薪年假，当年未休完的部分可以结转。"
        similar = "员工入职满一年享有带薪年假，未休完的部分最多结转五天。"
        unrelated = "飞机按经济舱报销，住宿标准按城市分级。"
        vectors = self.embedder.embed([base, similar, unrelated])
        self.assertGreater(cosine(vectors[0], vectors[1]), cosine(vectors[0], vectors[2]))

    def test_empty_text_returns_zero_vector(self):
        vector = self.embedder.embed([""])[0]
        self.assertEqual(len(vector), 256)
        self.assertEqual(sum(vector), 0.0)


class BuildEmbedderTest(unittest.TestCase):
    def test_unknown_provider(self):
        with self.assertRaises(ValueError):
            build_embedder("nope")

    def test_openai_requires_api_key(self):
        with self.assertRaises(EmbeddingError):
            build_embedder("openai", api_key=None)

    def test_fake_provider(self):
        embedder = build_embedder("fake", dim=64)
        self.assertEqual(embedder.dim, 64)

    def test_zero_dim_is_rejected_not_silently_replaced(self):
        """`dim or DEFAULT` 会把 0 当成“没传”。0 是非法维度，必须报错。"""
        for provider in ("fake", "openai"):
            with self.subTest(provider=provider):
                with self.assertRaises(ValueError):
                    build_embedder(provider, dim=0, api_key="k" if provider == "openai" else None)

    def test_negative_dim_is_rejected(self):
        with self.assertRaises(ValueError):
            build_embedder("fake", dim=-5)

    def test_omitted_dim_falls_back_to_provider_default(self):
        self.assertEqual(build_embedder("fake").dim, FAKE_DIM)
        self.assertEqual(build_embedder("openai", api_key="k").dim, 1536)


if __name__ == "__main__":
    unittest.main()
