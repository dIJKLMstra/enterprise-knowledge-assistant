from __future__ import annotations

import unittest

from app.chunking import Passage, chunk_passages


def prose_chunks(text: str, size: int, overlap: int) -> list[str]:
    return [chunk.text for chunk in chunk_passages([Passage(text)], size, overlap)]


class ChunkPassagesTest(unittest.TestCase):
    def test_empty_text_returns_no_chunks(self):
        self.assertEqual(prose_chunks("", size=100, overlap=10), [])
        self.assertEqual(prose_chunks("   \n\n  ", size=100, overlap=10), [])

    def test_short_text_is_single_chunk(self):
        text = "第一句话。第二句话。"
        chunks = prose_chunks(text, size=100, overlap=10)
        self.assertEqual(len(chunks), 1)
        self.assertEqual(chunks[0], text)

    def test_chunks_respect_size(self):
        text = "。".join(f"这是第{i}句测试文本，用来验证切分大小" for i in range(60)) + "。"
        chunks = prose_chunks(text, size=200, overlap=30)
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 200, f"超长 chunk: {len(chunk)}")

    def test_chunks_overlap(self):
        text = "。".join(f"第{i}句内容" for i in range(80)) + "。"
        chunks = prose_chunks(text, size=200, overlap=40)
        self.assertGreater(len(chunks), 2)
        for previous, current in zip(chunks, chunks[1:]):
            self.assertIn(previous[-10:], current, "相邻块之间应保留重叠内容")

    def test_single_long_sentence_is_hard_split(self):
        text = "啊" * 1200
        chunks = prose_chunks(text, size=300, overlap=50)
        self.assertGreaterEqual(len(chunks), 4)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 300)
        # 硬切不应丢字：首块从头开始，末块覆盖到结尾
        self.assertEqual(chunks[0], text[:300])
        self.assertTrue(chunks[-1].endswith(text[-100:]))
        self.assertEqual(len(chunks), 5)

    def test_markdown_headings_preserved(self):
        text = "# 标题\n\n这是一段正文。\n\n## 二级标题\n\n另一段正文。"
        chunks = prose_chunks(text, size=500, overlap=50)
        joined = "\n".join(chunks)
        self.assertIn("# 标题", joined)
        self.assertIn("## 二级标题", joined)
        self.assertIn("另一段正文。", joined)

    def test_formats_share_windows_and_keep_repeated_text_at_the_right_location(self):
        texts = ["a" * 50, "b" * 50, "a" * 50, "c" * 490]
        body = "\n\n".join(texts)
        expected = [body[:500], body[420:]]
        self.assertEqual(expected[0][-80:], expected[1][:80])
        for units in ([Passage(body)], [Passage(t, f"段{i}") for i, t in enumerate(texts)],
                      [Passage(t, f"页{i}", i) for i, t in enumerate(texts, 1)]):
            chunks = chunk_passages(units, 500, 80)
            self.assertEqual([c.text for c in chunks], expected)
            self.assertEqual(len(chunks[0].spans), 4)
            self.assertNotEqual(chunks[0].spans[0]["location"], chunks[0].spans[2]["location"])

    def test_invalid_arguments(self):
        with self.assertRaises(ValueError):
            prose_chunks("abc", size=0, overlap=0)
        with self.assertRaises(ValueError):
            prose_chunks("abc", size=10, overlap=10)
        with self.assertRaises(ValueError):
            prose_chunks("abc", size=10, overlap=-1)


if __name__ == "__main__":
    unittest.main()
