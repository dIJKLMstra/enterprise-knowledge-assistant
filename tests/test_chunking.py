from __future__ import annotations

import unittest

from app.chunking import chunk_text


class ChunkTextTest(unittest.TestCase):
    def test_empty_text_returns_no_chunks(self):
        self.assertEqual(chunk_text("", size=100, overlap=10), [])
        self.assertEqual(chunk_text("   \n\n  ", size=100, overlap=10), [])

    def test_short_text_is_single_chunk(self):
        text = "第一句话。第二句话。"
        chunks = chunk_text(text, size=100, overlap=10)
        self.assertEqual(len(chunks), 1)
        self.assertEqual(chunks[0], text)

    def test_chunks_respect_size(self):
        text = "。".join(f"这是第{i}句测试文本，用来验证切分大小" for i in range(60)) + "。"
        chunks = chunk_text(text, size=200, overlap=30)
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 200, f"超长 chunk: {len(chunk)}")

    def test_chunks_overlap(self):
        text = "。".join(f"第{i}句内容" for i in range(80)) + "。"
        chunks = chunk_text(text, size=200, overlap=40)
        self.assertGreater(len(chunks), 2)
        for previous, current in zip(chunks, chunks[1:]):
            self.assertIn(previous[-10:], current, "相邻块之间应保留重叠内容")

    def test_single_long_sentence_is_hard_split(self):
        text = "啊" * 1200
        chunks = chunk_text(text, size=300, overlap=50)
        self.assertGreaterEqual(len(chunks), 4)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 300)
        # 硬切不应丢字：首块从头开始，末块覆盖到结尾
        self.assertEqual(chunks[0], text[:300])
        self.assertTrue(chunks[-1].endswith(text[-100:]))
        self.assertEqual(len(chunks), 5)

    def test_markdown_headings_preserved(self):
        text = "# 标题\n\n这是一段正文。\n\n## 二级标题\n\n另一段正文。"
        chunks = chunk_text(text, size=500, overlap=50)
        joined = "\n".join(chunks)
        self.assertIn("# 标题", joined)
        self.assertIn("## 二级标题", joined)
        self.assertIn("另一段正文。", joined)

    def test_invalid_arguments(self):
        with self.assertRaises(ValueError):
            chunk_text("abc", size=0)
        with self.assertRaises(ValueError):
            chunk_text("abc", size=10, overlap=10)
        with self.assertRaises(ValueError):
            chunk_text("abc", size=10, overlap=-1)


if __name__ == "__main__":
    unittest.main()
