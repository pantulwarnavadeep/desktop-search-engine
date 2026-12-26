# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Navadeep Pantulwar
"""Handwriting OCR that resumes page by page and runs only while you are away."""
import json
from pathlib import Path

import pymupdf
import pytest

from deskfind import autoocr, cli, db as dbm, handwriting, ocr
from deskfind.indexer import index_roots


def scanned_pdf(path: Path, pages: int) -> Path:
    """An image-only PDF with `pages` pages, like a phone scan."""
    out = pymupdf.open()
    for n in range(pages):
        src = pymupdf.open()
        page = src.new_page(width=300, height=400)
        page.insert_text((40, 60), f"page {n + 1}", fontsize=14)
        pix = page.get_pixmap(dpi=50)
        out.new_page(width=300, height=400).insert_image(pymupdf.Rect(0, 0, 300, 400), pixmap=pix)
    path.parent.mkdir(parents=True, exist_ok=True)
    out.save(path)
    return path


@pytest.fixture
def handwritten(tmp_path, monkeypatch):
    """Index `root` with Windows OCR returning noise, so every scan counts as handwriting."""
    monkeypatch.setattr(ocr, "windows_available", lambda: True)
    monkeypatch.setattr(ocr, "windows_ocr_page", lambda page: "Tss Tolal sumof squaw")
    monkeypatch.setattr(ocr, "free_memory_gb", lambda: 8.0)
    reads = []

    def vision_page(page, url, model, timeout=300):
        reads.append(page.number)
        return f"notes on page {page.number + 1}"

    monkeypatch.setattr(ocr, "vision_page", vision_page)
    root = tmp_path / "A"
    db_path = tmp_path / "i.db"

    def index(*files):
        for name, pages in files:
            scanned_pdf(root / name, pages)
        db = dbm.connect(db_path)
        dbm.add_root(db, str(root))
        index_roots(db, [str(root)])
        return db

    return root, db_path, index, reads


class FakeLms:
    def __init__(self):
        self.calls, self.running, self.models = [], False, set()

    def available(self):
        return True

    def server_running(self):
        return self.running

    def start_server(self):
        self.calls.append("start")
        self.running = True
        return True

    def stop_server(self):
        self.calls.append("stop")
        self.running = False

    def loaded(self):
        return set(self.models)

    def load(self, model):
        self.calls.append(("load", model))
        self.models.add(model)
        return True

    def unload(self, model):
        self.calls.append(("unload", model))
        self.models.discard(model)


class FakeProbes:
    def __init__(self, idle=3600.0, free=8.0):
        self.idle, self.free = idle, free

    def idle_seconds(self):
        return self.idle() if callable(self.idle) else self.idle

    def on_battery(self):
        return False

    def screen_busy(self):
        return None

    def free_gb(self):
        return self.free


def turn_on(db_path, root, model="google/gemma-4-e4b"):
    db = dbm.connect(db_path)
    autoocr.set_settings(db, True, [str(root)])
    dbm.set_meta(db, "vision_model", model)
    db.commit()
    db.close()


def test_every_page_is_kept_and_a_stopped_run_resumes(handwritten):
    root, db_path, index, reads = handwritten
    db = index(("ML_NOTES.pdf", 3))
    scans = handwriting.waiting(db)
    assert [(Path(s.path).name, s.pages_left) for s in scans] == [("ML_NOTES.pdf", 3)]

    stop_after_two = lambda: "you came back" if len(reads) >= 2 else None
    first = handwriting.transcribe(db, scans, "u", "m", 60, should_stop=stop_after_two)
    assert first.stopped == "you came back" and first.pages == 2 and not first.finished
    (h,) = db.execute("SELECT byte_hash FROM files").fetchone()
    assert sorted(dbm.transcript_pages(db, h)) == [0, 1]
    assert handwriting.waiting(db)[0].pages_left == 1

    second = handwriting.transcribe(db, handwriting.waiting(db), "u", "m", 60)
    assert reads == [0, 1, 2]                                   # page 3 only, not the whole file again
    assert second.finished and dbm.transcript_pages(db, h) == {}
    assert dbm.transcripts(db)[h][1] == "notes on page 1\n\nnotes on page 2\n\nnotes on page 3"
    index_roots(db, [str(root)])
    assert db.execute("SELECT status FROM files").fetchone()[0] == "transcript"


def test_queue_is_fewest_pages_first_and_limited_to_the_chosen_folders(handwritten):
    root, db_path, index, reads = handwritten
    db = index(("Desktop/big.pdf", 3), ("Desktop/small.pdf", 1), ("Other/elsewhere.pdf", 1))
    names = [Path(s.path).name for s in handwriting.waiting(db, [str(root / "Desktop")])]
    assert names == ["small.pdf", "big.pdf"]
    assert len(handwriting.waiting(db)) == 3


def test_auto_waits_while_you_use_the_pc_or_ram_is_short(handwritten):
    root, db_path, index, reads = handwritten
    index(("scan.pdf", 1)).close()
    turn_on(db_path, root)
    lms = FakeLms()
    auto = autoocr.AutoOcr(db_path, probes=FakeProbes(idle=30), lms=lms)
    assert "using the PC" in auto.check().blocker
    auto.probes = FakeProbes(idle=3600, free=2.0)
    assert "2.0 GB" in auto.check().blocker                     # loading needs 5 GB
    assert lms.calls == [] and reads == []


def test_auto_reads_while_away_then_unloads_what_it_loaded(handwritten):
    root, db_path, index, reads = handwritten
    index(("DAA/scan.pdf", 2)).close()
    turn_on(db_path, root)
    lms, finished = FakeLms(), []
    auto = autoocr.AutoOcr(db_path, on_finished=finished.extend, probes=FakeProbes(), lms=lms)
    assert auto.check(wait=True).blocker is None
    assert lms.calls == ["start", ("load", "google/gemma-4-e4b"), ("unload", "google/gemma-4-e4b"), "stop"]
    assert [Path(p).name for p in finished] == ["scan.pdf"]     # handed to the watcher to index
    db = dbm.connect(db_path)
    assert dbm.get_meta(db, "ocr_auto_owned") is None
    assert autoocr.last_run(db)["ended"] == "all done" and autoocr.last_run(db)["pages"] == 2


def test_auto_pauses_when_you_come_back_and_resumes_later(handwritten):
    root, db_path, index, reads = handwritten
    index(("notes.pdf", 3)).close()
    turn_on(db_path, root)
    lms, finished = FakeLms(), []
    probes = FakeProbes(idle=lambda: 1.0 if reads else 3600.0)   # you touch the mouse after page 1
    auto = autoocr.AutoOcr(db_path, on_finished=finished.extend, probes=probes, lms=lms)
    auto.check(wait=True)
    db = dbm.connect(db_path)
    assert autoocr.last_run(db)["ended"] == "you came back" and reads == [0]
    assert ("unload", "google/gemma-4-e4b") in lms.calls and not lms.models and not finished

    probes.idle = 3600.0                                        # away again
    auto.check(wait=True)
    assert reads == [0, 1, 2] and [Path(p).name for p in finished] == ["notes.pdf"]


def test_a_model_left_loaded_by_a_crash_is_unloaded(handwritten):
    root, db_path, index, reads = handwritten
    db = dbm.connect(db_path)
    dbm.set_meta(db, "ocr_auto_owned", json.dumps({"model": "google/gemma-4-e4b", "server": True}))
    db.commit()
    lms = FakeLms()
    autoocr.AutoOcr(db_path, probes=FakeProbes(), lms=lms).check()
    assert lms.calls == [("unload", "google/gemma-4-e4b"), "stop"]
    assert dbm.get_meta(dbm.connect(db_path), "ocr_auto_owned") is None


def test_ocr_auto_command_turns_it_on_and_off(handwritten, capsys):
    root, db_path, index, reads = handwritten
    index(("scan.pdf", 2)).close()
    assert cli.main(["--db", str(db_path), "ocr", "auto", "on", str(root)]) == 0
    out = capsys.readouterr().out
    assert "is on" in out and "1 handwritten scan(s), 2 page(s)" in out
    on, scope = autoocr.settings(dbm.connect(db_path))
    assert on and scope == [str(root.resolve())]
    assert cli.main(["--db", str(db_path), "ocr", "auto", "off"]) == 0
    assert not autoocr.settings(dbm.connect(db_path))[0]
    assert cli.main(["--db", str(db_path), "ocr", "auto", "maybe"]) == 2
