# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Navadeep Pantulwar
"""Turn files into plain text. Every extractor may raise; the indexer records the error."""
from __future__ import annotations

import json
import re
from pathlib import Path

from . import config


def extract_text(path: Path) -> str:
    ext = path.suffix.lower()
    if ext == ".pdf":
        text = _pdf(path)
    elif ext == ".docx":
        text = _docx(path)
    elif ext == ".pptx":
        text = _pptx(path)
    elif ext == ".xlsx":
        text = _xlsx(path)
    elif ext == ".ipynb":
        text = _ipynb(path)
    elif ext in {".html", ".htm"}:
        text = _html(path)
    else:
        text = read_plain(path)
    return text[: config.MAX_TEXT_CHARS]


class NotText(Exception):
    """A file with a text-like extension that is really binary (e.g. .ts video segments)."""


def read_plain(path: Path) -> str:
    if path.stat().st_size > config.MAX_PLAIN_BYTES:
        raise NotText("too large for a plain-text file")
    raw = path.read_bytes()[: config.MAX_TEXT_CHARS * 4]
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="ignore")
    if b"\x00" in raw[:8192]:
        raise NotText("binary content")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="ignore")


def _pdf(path: Path) -> str:
    import pymupdf

    parts = []
    with pymupdf.open(path) as doc:
        for i, page in enumerate(doc):
            if i >= config.MAX_PDF_PAGES:
                break
            parts.append(page.get_text())
    return "\n".join(parts)


def _docx(path: Path) -> str:
    from docx import Document

    doc = Document(str(path))
    parts = []
    # Lab manuals often put the subject/title in the header.
    if doc.sections:
        parts += [p.text for p in doc.sections[0].header.paragraphs if p.text.strip()]
    parts += [p.text for p in doc.paragraphs]
    for table in doc.tables:
        for row in table.rows:
            seen = None
            for cell in row.cells:
                if cell.text != seen:          # merged cells repeat their text
                    parts.append(cell.text)
                    seen = cell.text
    return "\n".join(parts)


def _pptx(path: Path) -> str:
    return "\n".join(pptx_slides(path))


def pptx_slides(path: Path) -> list[str]:
    """The text of each slide (shapes, tables, groups, speaker notes)."""
    from pptx import Presentation
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    def shape_text(shape):
        if shape.shape_type == MSO_SHAPE_TYPE.GROUP:
            for sub in shape.shapes:
                yield from shape_text(sub)
        if getattr(shape, "has_text_frame", False) and shape.has_text_frame:
            yield shape.text_frame.text
        if getattr(shape, "has_table", False) and shape.has_table:
            for row in shape.table.rows:
                for cell in row.cells:
                    yield cell.text

    slides = []
    for slide in Presentation(str(path)).slides:
        parts = []
        for shape in slide.shapes:
            parts.extend(shape_text(shape))
        if slide.has_notes_slide:
            parts.append(slide.notes_slide.notes_text_frame.text)
        slides.append("\n".join(parts))
    return slides


def _xlsx(path: Path) -> str:
    return "\n".join(f"{title}\n{text}" for title, text in xlsx_sheets(path))


def xlsx_sheets(path: Path, max_rows: int = 2000) -> list[tuple[str, str]]:
    """(sheet name, its cells as text) for each sheet."""
    from openpyxl import load_workbook

    wb = load_workbook(str(path), read_only=True, data_only=True)
    sheets = []
    try:
        for ws in wb.worksheets:
            rows = []
            for row in ws.iter_rows(values_only=True, max_row=max_rows):
                cells = [str(v) for v in row if v is not None]
                if cells:
                    rows.append(" ".join(cells))
            sheets.append((ws.title, "\n".join(rows)))
    finally:
        wb.close()
    return sheets


def _ipynb(path: Path) -> str:
    nb = json.loads(read_plain(path))
    parts = []
    for cell in nb.get("cells", []):
        src = cell.get("source", "")
        parts.append("".join(src) if isinstance(src, list) else str(src))
    return "\n".join(parts)


_TAG = re.compile(r"<(script|style)\b.*?</\1>|<[^>]+>", re.S | re.I)


def _html(path: Path) -> str:
    return _TAG.sub(" ", read_plain(path))
