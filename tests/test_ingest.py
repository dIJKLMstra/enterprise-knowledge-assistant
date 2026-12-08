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


class SignatureTest(unittest.TestCase):
    """签名的职责：影响向量的参数变一个，就必须判定为「需要重嵌」。"""

    def _params(self, **overrides) -> IngestParams:
        base = dict(
            provider="local",
            model="BAAI/bge-m3",
            dim=1024,
            chunk_size=500,
            chunk_overlap=80,
            max_seq_length=1024,
            chunker_version=2,
        )
        base.update(overrides)
        return IngestParams(**base)

    def test_every_vector_affecting_param_changes_signature(self):
        baseline = self._params().signature("hash")
        variations = {
            "provider": self._params(provider="fake"),
            "model": self._params(model="other-model"),
            "dim": self._params(dim=768),
            "chunk_size": self._params(chunk_size=400, chunk_overlap=60),
            "chunk_overlap": self._params(chunk_overlap=40),
            # 截断上限变了，长块的向量会变 —— 不重嵌就会留脏数据
            "max_seq_length": self._params(max_seq_length=512),
            "chunker_version": self._params(chunker_version=99),
        }
        for name, params in variations.items():
            with self.subTest(param=name):
                self.assertNotEqual(baseline, params.signature("hash"))

    def test_identical_params_are_stable(self):
        self.assertEqual(self._params().signature("h"), self._params().signature("h"))

    def test_content_hash_is_part_of_signature(self):
        self.assertNotEqual(
            self._params().signature("a"), self._params().signature("b")
        )

    def test_max_seq_length_defaults_to_zero_for_length_agnostic_providers(self):
        params = IngestParams(
            provider="fake", model="fake-hashing", dim=128, chunk_size=100, chunk_overlap=10
        )
        self.assertEqual(params.max_seq_length, 0)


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
            (root / "keep.pdf").write_bytes(b"%PDF")
            (root / ".hidden.md").write_text("正文", encoding="utf-8")
            (root / ".hidden").mkdir()
            (root / ".hidden" / "x.md").write_text("正文", encoding="utf-8")
            (root / "node_modules").mkdir()
            (root / "node_modules" / "y.md").write_text("正文", encoding="utf-8")

            names = [p.name for p in iter_files(root)]
            self.assertEqual(names, ["keep.md", "keep.pdf"])

    def test_missing_path_raises(self):
        with self.assertRaises(FileNotFoundError):
            iter_files(Path("/definitely/not/here"))


if __name__ == "__main__":
    unittest.main()


class DryRunTest(unittest.TestCase):
    """dry-run 的退出码与 frontmatter 校验（ADR 0004）。

    dry-run 的作用是「写库前先确认」，所以它必须和真入库走同一套校验，
    且**有文件失败时返回非 0** —— 否则脚本会把它当成通过。
    """

    def _run(self, files: dict[str, str]):
        import io
        from contextlib import redirect_stderr, redirect_stdout

        from app.ingest import main

        with tempfile.TemporaryDirectory() as tmp:
            for name, content in files.items():
                (Path(tmp) / name).write_text(content, encoding="utf-8")
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = main([tmp, "--dry-run", "--provider", "fake"])
        return code, out.getvalue(), err.getvalue()

    def test_all_valid_returns_zero(self):
        code, out, _ = self._run({"a.md": "---\nacl: hr\n---\n# 标题\n正文。"})
        self.assertEqual(code, 0)
        self.assertIn("acl=hr", out)

    def test_unclosed_frontmatter_fails_the_run(self):
        code, out, err = self._run({"broken.md": "---\nacl: hr\n# 没闭合\n正文。"})
        self.assertEqual(code, 1, "有文件校验失败时 dry-run 必须返回非 0")
        self.assertIn("没有闭合", out)
        self.assertIn("1 个文件校验失败", err)

    def test_mixed_batch_reports_both(self):
        code, out, err = self._run(
            {
                "ok.md": "---\nacl: hr\n---\n# 好\n正文。",
                "bad.md": "---\nacl: hr\n正文。",
            }
        )
        self.assertEqual(code, 1)
        self.assertIn("acl=hr", out)
        self.assertIn("1 个文件校验失败", err)

    def test_sealed_document_is_reported(self):
        code, out, _ = self._run({"s.md": "---\nacl:\n---\n# 封存\n正文。"})
        self.assertEqual(code, 0)
        self.assertIn("封存", out)
