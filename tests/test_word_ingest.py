from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from docx import Document

from app.ingest import iter_files, main, read_document


class WordIngestTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "差旅制度.DOCX"

    def test_body_order_table_cells_and_long_paragraphs(self):
        word = Document()
        word.add_heading("差旅制度", level=1)
        word.add_paragraph()
        table = word.add_table(rows=2, cols=2)
        table.cell(0, 0).merge(table.cell(0, 1)).text = "住宿限额"
        table.cell(1, 0).text = "上海"
        table.cell(1, 1).text = "600 元"
        p = word.add_paragraph("出差前")
        p.add_run("先申请。" * 12).bold = True
        word.sections[0].footer.paragraphs[0].text = "仅限页脚"
        word.save(self.path)
        (self.path.parent / "~$差旅制度.DOCX").touch()

        self.assertEqual(iter_files(self.path.parent), [self.path])
        doc = read_document(self.path)
        self.assertEqual(doc.acl_tags, ("public",))
        chunks = doc.chunks(20, 3)
        self.assertEqual([(p.location, p.text) for p in doc.passages[:3]], [
            ("正文第 1 段", "差旅制度"), ("表 1 第 1 行", "住宿限额"),
            ("表 1 第 2 行", "上海\t600 元"),
        ])
        self.assertTrue(any(len(chunk.spans) > 1 for chunk in chunks))
        originals = {p.location: p.text for p in doc.passages}
        for chunk in chunks:
            self.assertLessEqual(len(chunk.text), 20)
            for span in chunk.spans:
                excerpt = chunk.text[span["start"]:span["end"]]
                self.assertTrue(originals[span["location"]][span["source_start"]:].startswith(excerpt))
        output = StringIO()
        with redirect_stdout(output):
            status = main([str(self.path.parent), "--provider", "fake", "--dry-run",
                           "--chunk-size", "20", "--chunk-overlap", "3"])
        self.assertEqual(status, 0)
        self.assertIn(f"共 {len(chunks)} chunks", output.getvalue())

    def test_frontmatter_is_stripped_without_renumbering(self):
        word = Document()
        word.add_paragraph("---")
        word.add_paragraph("acl: hr\n---\n仅人事可见。")
        word.save(self.path)
        doc = read_document(self.path, ("public",))
        self.assertEqual(doc.acl_tags, ("hr",))
        self.assertEqual([(p.location, p.text) for p in doc.passages],
                         [("正文第 2 段", "仅人事可见。")])

    def test_invalid_docx_reports_filename(self):
        self.path.write_bytes(b"not a Word file")
        with self.assertRaisesRegex(ValueError, self.path.name):
            read_document(self.path)
