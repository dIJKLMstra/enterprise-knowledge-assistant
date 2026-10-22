from __future__ import annotations

import io
import json
import unittest
from unittest import mock

from app.embedding import EmbeddingError, OpenAIEmbedder


class _FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.close()
        return False


def _response(payload: dict) -> _FakeResponse:
    return _FakeResponse(json.dumps(payload).encode("utf-8"))


class OpenAIEmbedderTest(unittest.TestCase):
    def setUp(self):
        self.embedder = OpenAIEmbedder(api_key="sk-test", model="text-embedding-3-small", dim=4, batch_size=2)

    def test_request_payload_and_order(self):
        captured = []

        def fake_urlopen(request, timeout=None):
            body = json.loads(request.data.decode("utf-8"))
            captured.append(body)
            # 故意乱序返回，验证按 index 排序
            return _response(
                {
                    "data": [
                        {"index": 1, "embedding": [0.5, 0.5, 0.5, 0.5]},
                        {"index": 0, "embedding": [1.0, 0.0, 0.0, 0.0]},
                    ]
                }
            )

        with mock.patch("app.embedding.urllib.request.urlopen", side_effect=fake_urlopen):
            vectors = self.embedder.embed(["a", "b"])

        self.assertEqual(vectors[0], [1.0, 0.0, 0.0, 0.0])
        self.assertEqual(vectors[1], [0.5, 0.5, 0.5, 0.5])
        self.assertEqual(captured[0]["model"], "text-embedding-3-small")
        self.assertEqual(captured[0]["input"], ["a", "b"])
        self.assertEqual(captured[0]["dimensions"], 4)

    def test_batching(self):
        calls = []

        def fake_urlopen(request, timeout=None):
            body = json.loads(request.data.decode("utf-8"))
            calls.append(len(body["input"]))
            return _response(
                {
                    "data": [
                        {"index": i, "embedding": [float(i), 0.0, 0.0, 0.0]}
                        for i in range(len(body["input"]))
                    ]
                }
            )

        with mock.patch("app.embedding.urllib.request.urlopen", side_effect=fake_urlopen):
            vectors = self.embedder.embed(["a", "b", "c", "d", "e"])

        self.assertEqual(calls, [2, 2, 1])
        self.assertEqual(len(vectors), 5)

    def test_dimension_mismatch_raises(self):
        def fake_urlopen(request, timeout=None):
            return _response({"data": [{"index": 0, "embedding": [1.0, 0.0]}]})

        with mock.patch("app.embedding.urllib.request.urlopen", side_effect=fake_urlopen):
            with self.assertRaises(EmbeddingError):
                self.embedder.embed(["a"])

    def test_http_error_is_wrapped(self):
        import urllib.error

        def fake_urlopen(request, timeout=None):
            raise urllib.error.HTTPError(
                url="https://api.openai.com/v1/embeddings",
                code=401,
                msg="Unauthorized",
                hdrs=None,
                fp=io.BytesIO(b'{"error":"invalid key"}'),
            )

        with mock.patch("app.embedding.urllib.request.urlopen", side_effect=fake_urlopen):
            with self.assertRaises(EmbeddingError) as ctx:
                self.embedder.embed(["a"])
        self.assertIn("401", str(ctx.exception))

    def test_no_dimensions_param_for_legacy_model(self):
        captured = []

        def fake_urlopen(request, timeout=None):
            captured.append(json.loads(request.data.decode("utf-8")))
            return _response({"data": [{"index": 0, "embedding": [0.0, 0.0, 0.0, 0.0]}]})

        embedder = OpenAIEmbedder(api_key="sk-test", model="text-embedding-ada-002", dim=4)
        with mock.patch("app.embedding.urllib.request.urlopen", side_effect=fake_urlopen):
            embedder.embed(["a"])

        self.assertNotIn("dimensions", captured[0])


if __name__ == "__main__":
    unittest.main()
