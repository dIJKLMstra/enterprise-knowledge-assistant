"""LocalEmbedder（bge-m3 主路径）的行为测试。

不下载 2GB 权重：用假的 sentence_transformers 模块验证我们自己的逻辑 ——
维度来源、校验、归一化、max_seq_length、缺依赖时的报错文案。
真实模型的行为在 tests/test_local_embedder_live.py（默认跳过）。
"""

from __future__ import annotations

import math
import sys
import unittest
from unittest.mock import MagicMock, patch

from app.config import DEFAULT_LOCAL_MODEL, Settings
from app.embedding import EmbeddingError, LocalEmbedder, build_embedder


def _fake_st_module(dim: int = 1024, vectors: list[list[float]] | None = None) -> MagicMock:
    """构造一个 sentence_transformers 模块替身。"""
    model = MagicMock()
    model.get_sentence_embedding_dimension.return_value = dim
    model.max_seq_length = 8192
    if vectors is None:
        vectors = [[1.0, 0.0, 0.0], [0.0, 2.0, 0.0]]

    def encode(texts, **kwargs):
        return vectors[: len(texts)]

    model.encode.side_effect = encode

    module = MagicMock()
    module.SentenceTransformer.return_value = model
    return module


class LocalEmbedderTest(unittest.TestCase):
    def _build(self, module, **kwargs):
        with patch.dict(sys.modules, {"sentence_transformers": module}):
            return LocalEmbedder(**kwargs)

    def test_dim_comes_from_model_not_config(self):
        embedder = self._build(_fake_st_module(dim=1024), model=DEFAULT_LOCAL_MODEL)
        self.assertEqual(embedder.dim, 1024)
        self.assertEqual(embedder.name, "local:BAAI/bge-m3")

    def test_default_model_is_bge_m3(self):
        embedder = self._build(_fake_st_module())
        self.assertEqual(embedder.model, DEFAULT_LOCAL_MODEL)

    def test_mismatched_dim_is_rejected_instead_of_truncated(self):
        module = _fake_st_module(dim=1024)
        with self.assertRaises(EmbeddingError) as ctx:
            self._build(module, dim=1536)
        message = str(ctx.exception)
        self.assertIn("1024", message)
        self.assertIn("1536", message)
        self.assertIn("由模型决定", message)

    def test_matching_dim_is_accepted(self):
        embedder = self._build(_fake_st_module(dim=1024), dim=1024)
        self.assertEqual(embedder.dim, 1024)

    def test_vectors_are_l2_normalized(self):
        # 故意给未归一化的向量，验证我们侧还会再归一化一次
        vectors = [[1.0, 1.0, 1.0], [0.0, 5.0, 0.0]]
        embedder = self._build(
            _fake_st_module(dim=3, vectors=vectors), model="m", max_seq_length=512
        )
        out = embedder.embed(["a", "b"])
        for vector in out:
            self.assertAlmostEqual(math.sqrt(sum(v * v for v in vector)), 1.0, places=9)

    def test_zero_vector_stays_zero(self):
        embedder = self._build(
            _fake_st_module(dim=3, vectors=[[0.0, 0.0, 0.0]]), model="m"
        )
        self.assertEqual(embedder.embed(["空"]), [[0.0, 0.0, 0.0]])

    def test_max_seq_length_is_applied(self):
        module = _fake_st_module()
        self._build(module, model="m", max_seq_length=512)
        self.assertEqual(module.SentenceTransformer.return_value.max_seq_length, 512)

    def test_empty_input_skips_model(self):
        module = _fake_st_module()
        embedder = self._build(module, model="m")
        self.assertEqual(embedder.embed([]), [])
        module.SentenceTransformer.return_value.encode.assert_not_called()

    def test_missing_dependency_message_points_to_local_requirements(self):
        with patch.dict(sys.modules, {"sentence_transformers": None}):
            with self.assertRaises(EmbeddingError) as ctx:
                LocalEmbedder()
        self.assertIn("requirements-local.txt", str(ctx.exception))

    def test_load_failure_mentions_mirror_and_offline(self):
        module = MagicMock()
        module.SentenceTransformer.side_effect = OSError("connection reset")
        with self.assertRaises(EmbeddingError) as ctx:
            self._build(module)
        self.assertIn("HF_ENDPOINT", str(ctx.exception))
        self.assertIn("HF_HUB_OFFLINE", str(ctx.exception))


class BuildEmbedderLocalTest(unittest.TestCase):
    def test_local_defaults_to_bge_m3(self):
        module = _fake_st_module(dim=1024)
        with patch.dict(sys.modules, {"sentence_transformers": module}):
            embedder = build_embedder("local")
        self.assertEqual(embedder.model, DEFAULT_LOCAL_MODEL)
        self.assertEqual(embedder.dim, 1024)

    def test_explicit_model_is_respected(self):
        module = _fake_st_module(dim=512)
        with patch.dict(sys.modules, {"sentence_transformers": module}):
            embedder = build_embedder("local", model="BAAI/bge-small-zh-v1.5")
        self.assertEqual(embedder.name, "local:BAAI/bge-small-zh-v1.5")


class SettingsDefaultsTest(unittest.TestCase):
    def test_default_provider_is_local(self):
        with patch.dict("os.environ", {}, clear=True):
            settings = Settings.from_env()
        self.assertEqual(settings.embedding_provider, "local")
        self.assertEqual(settings.embedding_model, DEFAULT_LOCAL_MODEL)
        # 维度留空 = 由模型决定，不能默默假设 1536
        self.assertIsNone(settings.embedding_dim)

    def test_local_model_default_follows_provider(self):
        with patch.dict("os.environ", {"EMBEDDING_PROVIDER": "fake"}, clear=True):
            self.assertEqual(Settings.from_env().embedding_model, "fake-hashing")
        with patch.dict("os.environ", {"EMBEDDING_PROVIDER": "openai"}, clear=True):
            self.assertEqual(
                Settings.from_env().embedding_model, "text-embedding-3-small"
            )

    def test_explicit_dim_is_parsed(self):
        with patch.dict("os.environ", {"EMBEDDING_DIM": "1024"}, clear=True):
            self.assertEqual(Settings.from_env().embedding_dim, 1024)

    def test_invalid_dim_rejected(self):
        with patch.dict("os.environ", {"EMBEDDING_DIM": "abc"}, clear=True):
            with self.assertRaises(ValueError):
                Settings.from_env()


if __name__ == "__main__":
    unittest.main()
