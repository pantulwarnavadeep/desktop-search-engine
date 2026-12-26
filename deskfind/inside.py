# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Navadeep Pantulwar
"""Look inside a few files, all the way: which one mentions X, and on which page.

The index keeps a summary of every file: capped text, 16 meaning chunks, no page numbers.
That is right for searching a whole PC, but not for "of these 10 lab manuals, the one with
the ER diagram". This module reads just the files you point at (the results of a search, a
folder or files you chose) from first page to last:

  PDF pages       their text; pages that are pictures go through Windows OCR
  photos          Windows OCR
  handwriting     only when asked (it takes a local vision model ~20 s a page); pages
                  the idle-time OCR already read are reused
  Office, text    slide by slide, sheet by sheet, section by section

and finds the pages that mention what you asked: the exact phrase, else all its words on
one page, else a close spelling (OCR slips), else the passages closest in meaning, which
are labelled as such. Page texts are kept by the file's bytes (SHA-256), so asking again is
instant and a changed file is read afresh. OneDrive online-only files are never downloaded.
"""
from __future__ import annotations

import html
import logging
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
from rapidfuzz import fuzz

from . import config, db as dbm
from .features import file_sha256

log = logging.getLogger("deskfind.inside")

IMAGES = {".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".gif", ".webp"}
READABLE = {".pdf", ".docx", ".pptx", ".xlsx", ".ipynb", ".html", ".htm"} | IMAGES
STOP = set("a an the of in on at to for and or with without about from by is are was were be it its this that "
           "these those one ones which who what where has have had having contains containing mentions mention "
           "mentioning says say talks talk file files document doc pdf page any some".split())


class Cancelled(Exception):
    pass


class HandwritingUnavailable(RuntimeError):
    """No vision model to read handwriting with; the message says how to get one."""


@dataclass
class Page:
    label: str                   # "p. 14", "slide 3", "sheet Marks", "section 2", "lines 81-160"
    text: str
    source: str                  # text | ocr | noisy (OCR looked like handwriting) | handwriting | transcript


@dataclass
class Hit:
    path: str
    page: str                    # where the best match is
    kind: str                    # exact | words | close | meaning
    score: float
    snippet: str                 # HTML: the passage, with the asked words in <b>
    pages: int = 1               # how many pages match
    order: int = 0               # position in the files looked at


@dataclass
class InsideOutcome:
    phrase: str
    hits: list[Hit] = field(default_factory=list)
    looked: int = 0                                          # files looked at
    read: int = 0                                            # of which read now (the rest from the cache)
    skipped: list[tuple[str, str]] = field(default_factory=list)   # (path, why)
    handwriting: list[str] = field(default_factory=list)    # files with handwritten pages not read yet
    seconds: float = 0.0

    @property
    def meaning_only(self) -> bool:
        return bool(self.hits) and all(h.kind == "meaning" for h in self.hits)


# --- reading -----------------------------------------------------------------------------------
def _check(cancel) -> None:
    if cancel is not None and cancel.is_set():
        raise Cancelled()


def _blocks(lines: list[str], label: str, size: int = 2500) -> list[Page]:
    """Group lines into pieces of about `size` characters, labelled by their line numbers."""
    pages, start, buf, n = [], 1, [], 0
    for i, line in enumerate(lines, 1):
        buf.append(line)
        n += len(line) + 1
        if n >= size:
            pages.append(Page(f"{label} {start}-{i}", "\n".join(buf), "text"))
            start, buf, n = i + 1, [], 0
    if any(s.strip() for s in buf):
        pages.append(Page(f"{label} {start}-{len(lines)}" if start != len(lines) else f"{label} {start}",
                          "\n".join(buf), "text"))
    return pages


def _office_pages(path: Path) -> list[Page]:
    from . import extract

    ext = path.suffix.lower()
    if ext == ".pptx":
        return [Page(f"slide {i}", t, "text") for i, t in enumerate(extract.pptx_slides(path), 1) if t.strip()]
    if ext == ".xlsx":
        return [Page(f"sheet {name}", t, "text") for name, t in extract.xlsx_sheets(path) if t.strip()]
    if ext == ".docx":
        text = extract._docx(path)
    elif ext == ".ipynb":
        text = extract._ipynb(path)
    elif ext in {".html", ".htm"}:
        text = extract._html(path)
    else:
        text = extract.read_plain(path)
    text = text[: config.INSIDE_MAX_CHARS]
    if ext in {".docx", ".html", ".htm"}:                          # no pages: numbered parts of ~2,500 characters
        return [Page(f"part {i}", p.text, p.source) for i, p in enumerate(_blocks(text.split("\n"), "lines"), 1)]
    return _blocks(text.split("\n"), "lines")


def _picture_page(page, label, *, saved: str | None, handwriting, cancel) -> Page:
    """A page that is a picture: an earlier handwriting transcript, Windows OCR, or (asked) the vision model."""
    from . import ocr

    if saved is not None:
        return Page(label, saved, "transcript")
    text, source = "", "noisy"
    if ocr.windows_available():
        try:
            text = ocr.windows_ocr_page(page)
            source = "ocr" if ocr.real_word_ratio(text) >= ocr.PRINTED_MIN_REAL else "noisy"
        except Exception as err:                                  # one bad page should not stop the rest
            log.info("OCR failed on %s: %s", label, err)
    if source == "noisy" and handwriting is not None:
        _check(cancel)
        return Page(label, handwriting(page), "handwriting")
    return Page(label, text, source)


def read_pages(path: Path, *, saved_pages: dict[int, str] | None = None, handwriting=None, progress=None,
               cancel=None) -> list[Page]:
    """Every page of one file. `handwriting(page) -> text` reads handwritten pages when given."""
    ext = path.suffix.lower()
    saved_pages = saved_pages or {}
    if ext == ".pdf" or ext in IMAGES:
        import pymupdf

        from . import ocr

        pages = []
        with pymupdf.open(path) as doc:
            count = min(len(doc), config.INSIDE_MAX_PAGES)
            for i in range(count):
                _check(cancel)
                page = doc[i]
                label = f"p. {i + 1}" if ext == ".pdf" else "picture"
                if ext in IMAGES or ocr.needs_ocr(page):
                    if progress:
                        progress(f"reading picture page {i + 1} of {count}" if ext == ".pdf" else "reading the picture")
                    pages.append(_picture_page(page, label, saved=saved_pages.get(i), handwriting=handwriting,
                                               cancel=cancel))
                else:
                    pages.append(Page(label, page.get_text(), "text"))
        return pages
    return _office_pages(path)


# --- the page cache ------------------------------------------------------------------------------
def _cached(db, h: str) -> list[Page] | None:
    if not db.execute("SELECT 1 FROM deep_files WHERE byte_hash = ?", (h,)).fetchone():
        return None
    db.execute("UPDATE deep_files SET used = ? WHERE byte_hash = ?", (time.time(), h))
    db.commit()                                                   # never leave the index locked
    return [Page(label, text, source) for label, text, source in db.execute(
        "SELECT label, text, source FROM deep_pages WHERE byte_hash = ? ORDER BY page", (h,))]


def _save(db, h: str, pages: list[Page]) -> None:
    now = time.time()
    db.execute("DELETE FROM deep_pages WHERE byte_hash = ?", (h,))
    db.executemany("INSERT INTO deep_pages (byte_hash, page, label, text, source) VALUES (?, ?, ?, ?, ?)",
                   [(h, i, p.label, p.text, p.source) for i, p in enumerate(pages)])
    db.execute("INSERT OR REPLACE INTO deep_files (byte_hash, pages, read_at, used) VALUES (?, ?, ?, ?)",
               (h, len(pages), now, now))
    old = [r[0] for r in db.execute("SELECT byte_hash FROM deep_files WHERE used < ?",
                                    (now - config.INSIDE_CACHE_DAYS * 86400,))]
    for stale in old:                                             # forget files not looked into for months
        db.execute("DELETE FROM deep_pages WHERE byte_hash = ?", (stale,))
        db.execute("DELETE FROM deep_files WHERE byte_hash = ?", (stale,))
    db.commit()


def _byte_hash(db, path: Path, st: os.stat_result) -> str:
    row = db.execute("SELECT byte_hash, size, modified FROM files WHERE path = ?", (str(path),)).fetchone()
    if row and row[0] and row[1] == st.st_size and abs((row[2] or 0) - st.st_mtime) < 1e-6:
        return row[0]
    return file_sha256(path)


def vision_reader(db):
    """A function that reads one handwritten page with the configured local vision model."""
    from . import ocr

    url = dbm.get_meta(db, "vision_url") or config.VISION_URL
    model = dbm.get_meta(db, "vision_model")
    served = ocr.vision_models(url)
    if model and model not in served:
        from .autoocr import LmStudio

        lms = LmStudio()
        if lms.available():
            if not lms.server_running():
                lms.start_server()
            lms.load(model)
            served = ocr.vision_models(url)
    if not model or model not in served:
        if served and not model:
            model = served[0]
        else:
            raise HandwritingUnavailable(
                "Reading handwriting needs a vision model in LM Studio (or Ollama). Set it up once with:  "
                "deskfind ocr --list   (see the README, 'Handwritten notes')")
    return lambda page: ocr.vision_page(page, url, model), f"vision:{model}"


# --- finding --------------------------------------------------------------------------------------
def terms(phrase: str) -> list[str]:
    words = [w for w in re.findall(r"[\w][\w'+#.\-]*", phrase.lower()) if w not in STOP]
    return words or re.findall(r"\w+", phrase.lower())


def _word_re(word: str) -> re.Pattern:
    stem = word[:-1] if len(word) > 4 and word.endswith("s") else word    # diagram / diagrams
    return re.compile(rf"(?<!\w){re.escape(stem)}", re.IGNORECASE)


def _snippet(text: str, start: int, end: int, words: list[str], phrase: str, span: bool = False) -> str:
    a = max(0, start - 90)
    b = min(len(text), end + 110)
    if a > 0 and 0 <= (sp := text.find(" ", a)) < start:      # start and end on whole words
        a = sp + 1
    if b < len(text) and (sp := text.rfind(" ", end, b)) > end:
        b = sp
    piece = text[a:b]
    marks = [(m.start(), m.end()) for w in words for m in _word_re(w).finditer(piece)]
    if phrase:
        marks += [(m.start(), m.end()) for m in re.finditer(re.escape(phrase), piece, re.IGNORECASE)]
    if span and end > start:                                      # a close match: bold what was matched
        marks.append((start - a, end - a))
    marks.sort(key=lambda m: (m[0], -m[1]))
    out, pos = [], 0
    for s, e in marks:
        if s < pos:
            continue
        end_word = re.match(r"\w*", piece[e:]).end()             # bold the whole word: "normaliz|ation"
        out.append(html.escape(piece[pos:s]) + "<b>" + html.escape(piece[s:e + end_word]) + "</b>")
        pos = e + end_word
    out.append(html.escape(piece[pos:]))
    return ("…" if a > 0 else "") + "".join(out) + ("…" if b < len(text) else "")


def match_page(text: str, phrase: str, words: list[str]) -> tuple[str, float, int, int] | None:
    """(kind, score, start, end) of the best match on one page, or None."""
    flat = " ".join(text.split())
    low = flat.lower()
    if len(low) != len(flat):                                     # rare Unicode case changes: keep offsets right
        low = "".join(c.lower() if len(c.lower()) == 1 else c for c in flat)
    p = " ".join(phrase.lower().split())
    if p and (i := low.find(p)) >= 0:
        return "exact", 3.0, i, i + len(p)
    spots = []
    for w in words:
        m = _word_re(w).search(low)
        if not m:
            break
        spots.append((m.start(), m.end()))
    else:
        if spots:
            a, b = min(s for s, _ in spots), max(e for _, e in spots)
            return "words", 2.0 + (0.5 if b - a < 250 else 0.0), a, b
    if len(p) >= 4:
        al = fuzz.partial_ratio_alignment(p, low, score_cutoff=86)
        if al is not None:
            return "close", 1.0 + al.score / 100, al.dest_start, al.dest_end
    return None


def find_in(pages_by_file: list[tuple[str, list[Page]]], phrase: str, embedder=None) -> list[Hit]:
    words = terms(phrase)
    hits = []
    for order, (path, pages) in enumerate(pages_by_file):
        best, count = None, 0
        for page in pages:
            m = match_page(page.text, phrase, words)
            if m:
                count += 1
                if best is None or m[1] > best[0][1]:
                    best = (m, page)
        if best:
            (kind, score, s, e), page = best
            flat = " ".join(page.text.split())
            hits.append(Hit(path, page.label, kind, score, _snippet(flat, s, e, words, phrase, kind == "close"),
                            count, order))
    if not hits and embedder is not None:
        hits = _closest(pages_by_file, phrase, words, embedder)
    hits.sort(key=lambda h: (-h.score, -h.pages, h.order))
    return hits


def _closest(pages_by_file, phrase, words, embedder) -> list[Hit]:
    """No page has the words: the passages nearest in meaning (labelled, never called a match)."""
    passages = []                                                 # (file order, page, text)
    for order, (_, pages) in enumerate(pages_by_file):
        mine = []
        for page in pages:
            flat = " ".join(page.text.split())
            mine += [(order, page, flat[i:i + 500]) for i in range(0, len(flat), 400) if flat[i:i + 500].strip()]
        passages += mine[: config.INSIDE_MEANING_PASSAGES]
    if not passages:
        return []
    vecs = embedder.encode([t for _, _, t in passages])
    sims = vecs @ embedder.encode([phrase])[0]
    best: dict[int, tuple[float, Page, str]] = {}
    for (order, page, text), sim in zip(passages, sims):
        if sim >= config.INSIDE_MEANING_MIN and (order not in best or sim > best[order][0]):
            best[order] = (float(sim), page, text)
    return [Hit(pages_by_file[o][0], page.label, "meaning", sim, _snippet(text, 0, 0, words, ""), 1, o)
            for o, (sim, page, text) in best.items()]


# --- the whole thing ---------------------------------------------------------------------------------
def look_inside(db, paths: list[str], phrase: str, *, handwriting: bool = False, embedder=None,
                progress=None, cancel=None) -> InsideOutcome:
    """Read the files (or take them from the cache) and find `phrase` in them, best first.

    progress(done, total, name, detail) is called as it goes; `cancel` is a threading.Event.
    """
    started = time.time()
    out = InsideOutcome(phrase)
    reader = method = None
    if handwriting:
        reader, method = vision_reader(db)
    paths = list(dict.fromkeys(paths))[: config.INSIDE_MAX_FILES]
    pages_by_file = []
    for n, raw in enumerate(paths, 1):
        _check(cancel)
        path = Path(raw)
        name = path.name

        def say(detail: str, n=n, name=name) -> None:
            if progress:
                progress(n - 1, len(paths), name, detail)

        say("")
        try:
            st = path.stat()
        except OSError:
            out.skipped.append((raw, "no longer there"))
            continue
        if getattr(st, "st_file_attributes", 0) & config.CLOUD_ATTRS:
            out.skipped.append((raw, "online-only in OneDrive (not downloaded)"))
            continue
        ext = path.suffix.lower()
        if ext not in READABLE and ext not in config.SUPPORTED:
            out.skipped.append((raw, "a kind of file deskfind can't read"))
            continue
        out.looked += 1
        try:
            h = _byte_hash(db, path, st)
            pages = _cached(db, h)
            noisy = [p for p in pages or [] if p.source == "noisy"]
            if pages is None or (reader and noisy):
                saved = dbm.transcript_pages(db, h)
                whole = dbm.transcripts(db).get(h) if not saved else None
                read_one = None
                if reader:
                    def read_one(page, h=h):
                        say(f"reading handwriting, page {page.number + 1}")
                        text = reader(page)
                        dbm.save_transcript_page(db, h, page.number, method, text)   # the idle OCR reuses it
                        db.commit()
                        return text
                pages = read_pages(path, saved_pages=saved, handwriting=read_one, cancel=cancel,
                                   progress=say)
                if whole and any(p.source == "noisy" for p in pages):           # read before, page numbers lost
                    pages.append(Page("handwriting (whole file)", whole[1], "transcript"))
                    pages = [Page(p.label, p.text, "ocr") if p.source == "noisy" else p for p in pages]
                _save(db, h, pages)
                out.read += 1
        except Cancelled:
            raise
        except HandwritingUnavailable:
            raise
        except Exception as err:
            log.info("could not read %s: %s", raw, err)
            out.skipped.append((raw, f"could not be read ({type(err).__name__})"))
            continue
        if any(p.source == "noisy" for p in pages):
            out.handwriting.append(raw)
        pages_by_file.append((raw, pages))
    if progress:
        progress(len(paths), len(paths), "", "looking for the words")
    out.hits = find_in(pages_by_file, phrase, embedder)
    out.seconds = time.time() - started
    return out
