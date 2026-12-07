"""Word 正文按文档顺序读取，位置使用段落号或表格行号。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from zipfile import BadZipFile

from docx import Document
from docx.opc.exceptions import PackageNotFoundError
from docx.table import Table
from docx.text.paragraph import Paragraph
from lxml.etree import XMLSyntaxError


@dataclass(frozen=True)
class Passage:
    text: str
    location: str | None = None


def _rows(table: Table):
    for row in table.rows:
        cells = []
        previous_cell = None
        for cell in row.cells:
            # Word represents a horizontally merged cell in multiple grid positions.
            if cell._tc is previous_cell:
                continue
            previous_cell = cell._tc
            parts = []
            for block in cell.iter_inner_content():
                if isinstance(block, Paragraph):
                    parts.append(block.text)
                else:
                    parts.extend(_rows(block))
            cells.append("\n".join(parts))
        yield "\t".join(cells)


def read_word(path: Path) -> list[Passage]:
    try:
        document = Document(path)
        passages = []
        paragraph_number = table_number = 0
        for block in document.iter_inner_content():
            if isinstance(block, Paragraph):
                paragraph_number += 1
                if text := block.text.strip():
                    passages.append(Passage(text, f"正文第 {paragraph_number} 段"))
            else:
                table_number += 1
                for number, row in enumerate(_rows(block), start=1):
                    if row.strip():
                        passages.append(Passage(row.strip(), f"表 {table_number} 第 {number} 行"))
        return passages
    except (BadZipFile, PackageNotFoundError, XMLSyntaxError, KeyError, ValueError) as exc:
        raise ValueError(f"无法读取 Word 文档 {path.name}，请确认文件是可打开的 .docx") from exc
