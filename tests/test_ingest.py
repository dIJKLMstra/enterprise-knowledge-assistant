from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app.config import PROJECT_ROOT
from app.ingest import (
    IngestParams,
    extract_title,
    iter_files,
    read_text,
    source_path_for,
    validate_params,
)


class ValidateParamsTest(unittest.TestCase):
    def _params(self, **overrides) -> IngestParams:
        base = dict(
            provider="fake", model="m", dim=128, chunk_size=100, chunk_overlap=10
        )
        base.update(overrides)
        return IngestParams(**base)

    def test_accepts_valid(self):
        validate_params(self._params())

    def test_rejects_zero_overlap_equal_to_size(self):
        with self.assertRaises(ValueError):
            validate_params(self._params(chunk_size=10, chunk_overlap=10))

    def test_rejects_negative_overlap(self):
        with self.assertRaises(ValueError):
            validate_params(self._params(chunk_overlap=-1))

    def test_rejects_zero_size_and_dim(self):
        with self.assertRaises(ValueError):
            validate_params(self._params(chunk_size=0, chunk_overlap=0))
        with self.assertRaises(ValueError):
            validate_params(self._params(dim=0))


class ReadTextTest(unittest.TestCase):
    def test_reads_utf8(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.md"
            path.write_text("你好，世界。", encoding="utf-8")
            self.assertEqual(read_text(path), "你好，世界。")

    def test_strips_bom(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bom.md"
            path.write_bytes("\ufeff# 标题\n\n正文。".encode("utf-8"))
            text = read_text(path)
            self.assertTrue(text.startswith("# 标题"))
            self.assertFalse(text.startswith("\ufeff"))

    def test_non_utf8_raises_instead_of_garbling(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "gbk.txt"
            path.write_bytes("年假制度".encode("gb18030"))
            with self.assertRaises(ValueError) as ctx:
                read_text(path)
            self.assertIn("UTF-8", str(ctx.exception))


class ExtractTitleTest(unittest.TestCase):
    def test_uses_first_h1(self):
        self.assertEqual(extract_title("# 员工手册\n\n正文", "fallback"), "员工手册")

    def test_falls_back(self):
        self.assertEqual(extract_title("没有标题的正文", "fallback"), "fallback")


class SourcePathTest(unittest.TestCase):
    def test_relative_to_project_root(self):
        path = PROJECT_ROOT / "data" / "samples" / "x.md"
        self.assertEqual(source_path_for(path), "data/samples/x.md")

    def test_same_file_same_identity_regardless_of_scan_root(self):
        path = PROJECT_ROOT / "data" / "samples" / "hr" / "x.md"
        self.assertEqual(source_path_for(path), "data/samples/hr/x.md")


class IterFilesTest(unittest.TestCase):
    def test_filters_suffix_and_hidden(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "keep.md").write_text("正文", encoding="utf-8")
            (root / "skip.pdf").write_bytes(b"%PDF")
            (root / ".hidden.md").write_text("正文", encoding="utf-8")
            (root / ".hidden").mkdir()
            (root / ".hidden" / "x.md").write_text("正文", encoding="utf-8")
            (root / "node_modules").mkdir()
            (root / "node_modules" / "y.md").write_text("正文", encoding="utf-8")

            names = [p.name for p in iter_files(root)]
            self.assertEqual(names, ["keep.md"])

    def test_missing_path_raises(self):
        with self.assertRaises(FileNotFoundError):
            iter_files(Path("/definitely/not/here"))


if __name__ == "__main__":
    unittest.main()
