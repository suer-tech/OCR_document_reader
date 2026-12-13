"""Bounded, local extraction of visible Word paragraphs in document order."""
from __future__ import annotations

import io
from collections.abc import Iterator
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
MAX_EXPANDED_BYTES = 32 * 1024 * 1024
REMOVED = {W + "del", W + "moveFrom"}
CELL_WHITESPACE = str.maketrans("\t\r\n", "   ")


def _row_cells(node: ET.Element) -> Iterator[ET.Element]:
    """Descend through cell wrappers, stopping at each cell so nested tables stay inside it."""
    for child in node:
        if child.tag == W + "tc":
            yield child
        elif child.tag not in REMOVED and child.tag not in {W + "tbl", W + "tr"}:
            yield from _row_cells(child)


def extract_docx_text(content: bytes, *, preserve_table_rows: bool = False) -> str:
    try:
        with ZipFile(io.BytesIO(content)) as archive:
            entries = archive.infolist()
            if len(entries) > 2000 or sum(x.file_size for x in entries) > MAX_EXPANDED_BYTES:
                raise ValueError("DOCX archive exceeds the expanded size limit")
            if any(x.flag_bits & 1 for x in entries):
                raise ValueError("Encrypted DOCX is not supported")
            if "[Content_Types].xml" not in archive.namelist():
                raise ValueError("DOCX package is missing content types")
            xml = archive.read("word/document.xml")
        root = ET.fromstring(xml)
    except (BadZipFile, KeyError, ET.ParseError, RuntimeError) as exc:
        raise ValueError("Invalid DOCX document") from exc
    if root.tag != W + "document":
        raise ValueError("Invalid DOCX document root")
    body = root.find(W + "body")
    if body is None:
        raise ValueError("DOCX document has no body")

    def visible(node):
        if node.tag in REMOVED:
            return ""
        if node.tag == W + "t":
            return node.text or ""
        if node.tag in {W + "tab", W + "br", W + "cr"}:
            return " "
        return "".join(visible(child) for child in node)

    def paragraphs(node, *, in_cell=False):
        if node.tag in REMOVED:
            return
        if node.tag == W + "p":
            yield visible(node)
            return
        if preserve_table_rows and node.tag == W + "tr":
            cells = [
                " ".join(paragraphs(cell, in_cell=True)).translate(CELL_WHITESPACE).strip()
                for cell in _row_cells(node)
            ]
            if not in_cell:
                yield "\t".join(cells)
            elif any(cells):
                # Do not let a nested table add columns to the containing row.
                yield "[" + " | ".join(cells) + "]"
            return
        for child in node:
            yield from paragraphs(child, in_cell=in_cell)

    # Paragraphs inside table cells remain in their original reading order.
    text = "\n".join(paragraphs(body))
    if not text.strip():
        raise ValueError("DOCX has no readable text; export image-only documents to PDF")
    # Boundary tabs encode empty columns in the first or last row.
    return text.strip(" \r\n") if preserve_table_rows else text.strip()


def read_docx_text(file_path: str, *, preserve_table_rows: bool = False) -> str:
    return extract_docx_text(Path(file_path).read_bytes(), preserve_table_rows=preserve_table_rows)
