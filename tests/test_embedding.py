from __future__ import annotations

import math
import unittest

from app.embedding import EmbeddingError, FakeEmbedder, build_embedder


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


if __name__ == "__main__":
    unittest.main()
