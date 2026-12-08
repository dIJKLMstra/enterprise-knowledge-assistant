"""Extract searchable PDF text and display an indexed page as a static image."""

from contextlib import closing
from io import BytesIO
from threading import Lock

import pypdfium2 as pdfium

from .chunking import Passage

# PDFium requires serialization even for independent documents in the same process.
_pdf_lock = Lock()


def read_pdf(data: bytes) -> list[Passage]:
    pages = []
    try:
        with _pdf_lock, pdfium.PdfDocument(data) as doc:
            for index in range(len(doc)):
                with closing(doc[index]) as page, closing(page.get_textpage()) as text_page:
                    text = text_page.get_text_bounded().replace("\r\n", "\n").strip()
                if text:
                    number = index + 1
                    pages.append(Passage(text, f"第 {number} 页", number))
    except pdfium.PdfiumError as exc:
        raise ValueError("无法读取 PDF，请检查文件是否损坏或需要打开密码") from exc
    if not pages:
        raise ValueError("PDF 没有可提取的正文，请先对扫描件进行 OCR")
    return pages


def page_png(data: bytes, number: int) -> bytes:
    with _pdf_lock, pdfium.PdfDocument(data) as doc, closing(doc[number - 1]) as page:
        scale = min(2, 1800 / max(page.get_size()))
        with closing(page.render(scale=scale)) as bitmap:
            with bitmap.to_pil() as image, BytesIO() as output:
                image.save(output, format="PNG")
                return output.getvalue()
