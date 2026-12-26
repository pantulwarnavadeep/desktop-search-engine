# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Navadeep Pantulwar
"""Scanned PDFs: printed pages via Windows OCR, handwriting via a (mocked) local vision model."""
import shutil
from datetime import datetime
from pathlib import Path

import pymupdf
import pytest

from deskfind import cli, db as dbm, ocr
from deskfind.indexer import index_roots
from deskfind.search import Searcher
from deskfind.session import Session

PAGE_TEXT = ("Dijkstra shortest path algorithm. The algorithm keeps a priority queue of vertices "
             "ordered by tentative distance and relaxes every outgoing edge of the closest vertex.")


def scanned_pdf(path: Path, text: str = PAGE_TEXT) -> Path:
    """An image-only PDF, like a phone scan: text rendered to pixels, no text layer."""
    src = pymupdf.open()
    page = src.new_page(width=595, height=842)
    page.insert_textbox(pymupdf.Rect(50, 60, 545, 800), text, fontsize=16)
    pix = page.get_pixmap(dpi=150)
    out = pymupdf.open()
    out.new_page(width=595, height=842).insert_image(pymupdf.Rect(0, 0, 595, 842), pixmap=pix)
    path.parent.mkdir(parents=True, exist_ok=True)
    out.save(path)
    return path


def session_for(db):
    return Session(Searcher(db), now=datetime.now(), opener=lambda p: None, revealer=lambda p: None)


def test_real_word_ratio_separates_text_from_noise():
    assert ocr.real_word_ratio("The algorithm keeps a priority queue of vertices") > 0.8
    assert ocr.real_word_ratio("Junnng mde Arndaiocy enet ueb Cener kah dclo") < 0.4


@pytest.mark.skipif(not ocr.windows_available(), reason="Windows OCR not available")
def test_printed_scan_is_read_with_windows_ocr(tmp_path):
    pdf = scanned_pdf(tmp_path / "scans" / "DocScan 12 Dec.pdf")
    assert pymupdf.open(pdf)[0].get_text().strip() == ""          # really no text layer
    text, kind = ocr.read_pdf(pdf)
    assert kind == "ocr" and "priority queue" in text.lower()

    db = dbm.connect(tmp_path / "i.db")
    index_roots(db, [str(tmp_path / "scans")])
    assert db.execute("SELECT status FROM files").fetchone()[0] == "ocr"
    reply = session_for(db).handle("dijkstra shortest path notes")
    assert reply.outcome.results[0].name == "DocScan 12 Dec.pdf"


def test_handwriting_noise_is_not_indexed(tmp_path, monkeypatch):
    pdf = scanned_pdf(tmp_path / "scans" / "ML notes.pdf")
    monkeypatch.setattr(ocr, "windows_available", lambda: True)
    monkeypatch.setattr(ocr, "windows_ocr_page", lambda page: "Tss Tolal sumof squaw Rss MuttipleLhayseghusion")
    text, kind = ocr.read_pdf(pdf)
    assert kind == "handwritten" and text.strip() == ""


def test_transcript_makes_handwriting_searchable_and_survives_a_move(tmp_path, monkeypatch, capsys):
    root = tmp_path / "A"
    pdf = scanned_pdf(root / "machineLearning" / "ML_NOTES.pdf", "x")
    monkeypatch.setattr(ocr, "windows_available", lambda: True)
    monkeypatch.setattr(ocr, "windows_ocr_page", lambda page: "Tss Tolal sumof squaw")
    db_path = tmp_path / "i.db"
    db = dbm.connect(db_path)
    dbm.add_root(db, str(root))
    index_roots(db, [str(root)])
    assert db.execute("SELECT status FROM files").fetchone()[0] == "handwritten"

    # `deskfind ocr` with a mocked local vision server
    monkeypatch.setattr(ocr, "vision_models", lambda url: ["google/gemma-4-e4b"])
    monkeypatch.setattr(ocr, "transcribe_pdf", lambda *a, **k: (
        "Multiple linear regression. Total sum of squares. Root mean squared error RMSE."))
    assert cli.main(["--db", str(db_path), "ocr"]) == 0
    assert "now searchable" in capsys.readouterr().out
    db = dbm.connect(db_path)
    assert db.execute("SELECT status FROM files").fetchone()[0] == "transcript"
    reply = session_for(db).handle("root mean squared error notes")
    assert reply.outcome.results[0].name == "ML_NOTES.pdf"

    # Moving or copying the scan reuses the transcript (keyed by the file's bytes).
    shutil.copy2(pdf, root / "ML_NOTES copy.pdf")
    index_roots(db, [str(root)])
    assert {s for (s,) in db.execute("SELECT status FROM files")} == {"transcript"}


def test_ocr_command_explains_how_to_start_a_model(tmp_path, monkeypatch, capsys):
    db_path = tmp_path / "i.db"
    db = dbm.connect(db_path)
    db.execute("INSERT INTO files (path, root, name, ext, tier, status, size, modified, created, indexed_at) "
               "VALUES ('C:/x/a.pdf', 'C:/x', 'a.pdf', '.pdf', 'content', 'handwritten', 1, 1, 1, 1)")
    db.commit()
    monkeypatch.setattr(ocr, "vision_models", lambda url: [])
    assert cli.main(["--db", str(db_path), "ocr"]) == 1
    assert "lms server start" in capsys.readouterr().out


def test_exclude_list_survives_a_schema_rebuild(tmp_path):
    db = dbm.connect(tmp_path / "i.db")
    dbm.set_excludes(db, ["C:/Windows"])
    dbm.save_transcript(db, "abc", "vision:m", "kept")
    dbm.set_meta(db, "schema_version", "old")
    db.commit()
    db.close()
    db = dbm.connect(tmp_path / "i.db")                         # triggers the rebuild
    assert dbm.excludes(db) == ["C:/Windows"] and dbm.transcripts(db)["abc"][1] == "kept"


def test_saved_transcript_is_picked_up_after_an_interrupted_run(tmp_path, monkeypatch):
    root = tmp_path / "A"
    scanned_pdf(root / "DAA" / "DocScanner 8 Feb.pdf", "x")
    monkeypatch.setattr(ocr, "windows_available", lambda: True)
    monkeypatch.setattr(ocr, "windows_ocr_page", lambda page: "Tss Tolal sumof")
    db = dbm.connect(tmp_path / "i.db")
    index_roots(db, [str(root)])
    (h,) = db.execute("SELECT byte_hash FROM files").fetchone()
    dbm.save_transcript(db, h, "vision:m", "Theta notation and recurrence relations")   # then the run died
    db.commit()
    index_roots(db, [str(root)])                                  # any later scan finishes the job
    assert db.execute("SELECT status FROM files").fetchone()[0] == "transcript"


def test_transcription_stops_cleanly_when_memory_is_low(tmp_path, monkeypatch):
    pdf = scanned_pdf(tmp_path / "s.pdf")
    monkeypatch.setattr(ocr, "free_memory_gb", lambda: 0.3)
    with pytest.raises(ocr.LowMemory):
        ocr.transcribe_pdf(pdf, "http://localhost:1/v1", "m", 10)
