# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Navadeep Pantulwar
"""The handwriting queue: which scans still need a vision model, and reading them.

Shared by `deskfind ocr` (you run it) and the watcher's idle-time runner (autoocr.py).
Pages are saved one at a time, so a run that stops for any reason resumes where it
left off. Files with the fewest pages left go first, so whole files finish early.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path

from . import db as dbm, ocr
from .db import norm


@dataclass
class Scan:
    id: int
    path: str
    byte_hash: str
    pages: int | None          # image pages to read (None: the file could not be opened)
    pages_done: int

    @property
    def pages_left(self) -> int:
        return max(0, (self.pages or 0) - self.pages_done) if self.pages is not None else 10**6


@dataclass
class RunResult:
    finished: list[str] = field(default_factory=list)   # paths whose whole transcript is saved
    pages: int = 0                                       # pages read in this run
    stopped: str | None = None                           # why it stopped early, if it did


def in_scope(path: str, scope: list[str] | None) -> bool:
    if not scope:
        return True
    p = norm(path)
    return any(p == norm(s).rstrip("\\") or p.startswith(norm(s).rstrip("\\") + "\\") for s in scope)


def waiting(db, scope: list[str] | None = None, max_pages: int = 60) -> list[Scan]:
    """Handwritten scans without a transcript, fewest pages left first."""
    have = {h for (h,) in db.execute("SELECT byte_hash FROM transcripts")}
    started = dict(db.execute("SELECT byte_hash, COUNT(*) FROM transcript_pages GROUP BY byte_hash"))
    out, seen = [], set()
    for fid, path, byte_hash in db.execute(
            "SELECT id, path, byte_hash FROM files WHERE status = 'handwritten' ORDER BY modified DESC").fetchall():
        if not in_scope(path, scope) or (byte_hash and byte_hash in have):
            continue
        if byte_hash:
            if byte_hash in seen:                        # an identical copy is read once
                continue
            seen.add(byte_hash)
        try:
            pages = len(ocr.image_pages(Path(path), max_pages))
        except Exception:
            pages = None
        out.append(Scan(fid, path, byte_hash, pages, started.get(byte_hash, 0)))
    out.sort(key=lambda s: (s.pages_left, s.path.lower()))
    return out


def transcribe(db, scans: list[Scan], url: str, model: str, max_pages: int, *, should_stop=None,
               min_free_gb: float = 1.0, say=None, progress=None) -> RunResult:
    """Read the scans in order, saving every page. Stops early if `should_stop` gives a reason."""
    say = say or (lambda msg: None)
    method = f"vision:{model}"
    result = RunResult()
    for n, scan in enumerate(scans, 1):
        say(f"[{n}/{len(scans)}] {scan.path}")
        if dbm.transcripts(db).get(scan.byte_hash):          # finished meanwhile (e.g. a copy)
            result.finished.append(scan.path)
            continue
        done = dbm.transcript_pages(db, scan.byte_hash)
        if done:
            say(f"    resuming: {len(done)} page(s) already read")

        def keep(page: int, text: str, h=scan.byte_hash) -> None:
            dbm.save_transcript_page(db, h, page, method, text)
            db.commit()
            result.pages += 1

        started = time.time()
        try:
            text = ocr.transcribe_pdf(Path(scan.path), url, model, max_pages, progress=progress,
                                      min_free_gb=min_free_gb, done=done, on_page=keep,
                                      should_stop=should_stop)
        except ocr.Paused as why:
            result.stopped = str(why)
            break
        except Exception as err:
            say(f"    failed: {err}")
            continue
        if not text.strip():
            say("    no text found")
            continue
        dbm.finish_transcript(db, scan.byte_hash, method, text)
        db.commit()
        result.finished.append(scan.path)
        say(f"    {len(text.split()):,} words in {time.time() - started:.0f}s")
    return result
