import unittest
from io import BytesIO
from pathlib import Path

import pypdfium2 as pdfium

from app.ingest import read_document
from app.pdf import read_pdf


class PdfIngestTest(unittest.TestCase):
    def test_long_pages_split_without_crossing_blank_pages(self):
        path = Path(__file__).parent / "fixtures" / "travel-limits.pdf"
        document = read_document(path, default_acl=("finance",))
        self.assertEqual(document.acl_tags, ("finance",))
        self.assertEqual([p.page_number for p in document.passages], [1, 3])
        chunks = document.chunks(size=5, overlap=1)
        self.assertGreater(len(chunks), 2)
        for chunk in chunks:
            passage = next(p for p in document.passages if p.page_number == chunk.page_number)
            self.assertIn(chunk.text, passage.text)
            self.assertTrue(chunk.location.startswith(passage.location))

    def test_image_only_or_blank_pdf_reports_missing_text(self):
        with pdfium.PdfDocument.new() as pdf, BytesIO() as buffer:
            pdf.new_page(100, 100).close()
            pdf.save(buffer)
            with self.assertRaisesRegex(ValueError, "OCR"):
                read_pdf(buffer.getvalue())

    def test_invalid_pdf_reports_read_error(self):
        with self.assertRaisesRegex(ValueError, "无法读取 PDF"):
            read_pdf(b"not a PDF")
