"""bge-m3 真机冒烟：需要已下载模型，默认跳过。

    EKA_TEST_LOCAL_MODEL=1 .venv/bin/python -m unittest tests.test_local_embedder_live -v

验证的是「真模型接进链路后仍然成立」的三件事：维度、归一化、语义区分度。
"""

from __future__ import annotations

import math
import os
import unittest

from app.config import DEFAULT_LOCAL_MODEL, DEFAULT_LOCAL_DIM
from app.embedding import build_embedder

ENABLED = os.getenv("EKA_TEST_LOCAL_MODEL") == "1"


@unittest.skipUnless(ENABLED, "需要真实 bge-m3 权重，设置 EKA_TEST_LOCAL_MODEL=1 启用")
class LiveBgeM3Test(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.embedder = build_embedder("local")

    def test_model_identity(self):
        self.assertEqual(self.embedder.name, f"local:{DEFAULT_LOCAL_MODEL}")
        self.assertEqual(self.embedder.dim, DEFAULT_LOCAL_DIM)

    def test_vectors_are_unit_length(self):
        vector = self.embedder.embed(["员工年假怎么计算"])[0]
        norm = math.sqrt(sum(value * value for value in vector))
        self.assertAlmostEqual(norm, 1.0, places=5)

    def test_batch_shape_matches_input(self):
        vectors = self.embedder.embed(["甲", "乙", "丙"])
        self.assertEqual(len(vectors), 3)
        self.assertTrue(all(len(v) == self.embedder.dim for v in vectors))

    def test_semantic_separation_on_chinese_policy_text(self):
        query = "年假没休完可以转到明年吗"
        same_topic = "当年未休完的年假最多结转五天至次年第一季度。"
        other_topic = "出差住宿一线城市每晚不超过六百元，超标部分个人承担。"
        q, a, b = self.embedder.embed([query, same_topic, other_topic])
        cosine = lambda x, y: sum(i * j for i, j in zip(x, y))  # 已归一化
        self.assertGreater(cosine(q, a), cosine(q, b) + 0.1)

    def test_similar_paraphrase_scores_high(self):
        a, b = self.embedder.embed(
            ["员工入职满一年后享有带薪年假。", "满一年工龄就有带薪年休假。"]
        )
        self.assertGreater(sum(i * j for i, j in zip(a, b)), 0.85)


if __name__ == "__main__":
    unittest.main()
