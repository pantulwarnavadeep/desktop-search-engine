# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Navadeep Pantulwar
"""Make scanned PDFs searchable.

Two engines, both offline, chosen by what the page is:

  printed scans    Windows' built-in OCR (Windows.Media.Ocr): no model download,
                   0.1-0.3 s a page. Runs automatically while indexing.
  handwriting      Windows OCR returns noise on handwriting, so pages whose output is
                   mostly not real words are not indexed as text. They are queued, and
                   `deskfind ocr` transcribes them with a local vision model behind an
                   OpenAI-compatible server (LM Studio or Ollama), about 20 s a page on a
                   laptop GPU. Nothing leaves the computer. `deskfind ocr auto on` lets
                   the watcher do this while you are away (autoocr.py).

Measured on the author's scans: printed pages give 67-93% dictionary words and
handwritten notes 0-45%, so the 60% cut-off separates them cleanly.
"""
from __future__ import annotations

import asyncio
import base64
import glob
import json
import os
import re
import sys
import urllib.request
from pathlib import Path

from . import config

PRINTED_MIN_REAL = 0.60          # share of dictionary words for OCR output to count as text
MIN_TEXT_LAYER = 20              # characters: fewer means the page is an image
VISION_PROMPT = ("Transcribe all the text on this page, handwritten or printed, as plain text, line by "
                 "line. Write formulas in plain words or simple ASCII, not LaTeX. Output only the transcription.")

_vocab: set[str] | None = None
_engine = None


# --- word quality ----------------------------------------------------------------------------------
def _load_vocab() -> set[str]:
    """Whole English words from the embedding model's vocabulary (already on disk)."""
    global _vocab
    if _vocab is None:
        hub = os.environ.get("HF_HUB_CACHE") or os.path.join(
            os.environ.get("HF_HOME", os.path.expanduser("~/.cache/huggingface")), "hub")
        files = glob.glob(os.path.join(hub, "models--sentence-transformers--all-MiniLM-L6-v2", "snapshots", "*", "vocab.txt"))
        words: set[str] = set()
        if files:
            with open(files[0], encoding="utf-8") as fh:
                words = {w.strip() for w in fh if w.strip().isalpha() and len(w.strip()) > 2}
        _vocab = words
    return _vocab


def real_word_ratio(text: str) -> float:
    vocab = _load_vocab()
    found = re.findall(r"[A-Za-z]{3,}", text)
    if not found:
        return 0.0
    if not vocab:                    # no dictionary available: trust the engine
        return 1.0
    return sum(w.lower() in vocab for w in found) / len(found)


# --- Windows OCR -----------------------------------------------------------------------------------
def windows_available() -> bool:
    return _windows_engine() is not None


def _windows_engine():
    global _engine
    if _engine is None:
        _engine = False
        if sys.platform == "win32" and not os.environ.get("DESKFIND_NO_OCR"):
            try:
                from winrt.windows.media.ocr import OcrEngine

                _engine = OcrEngine.try_create_from_user_profile_languages() or False
            except Exception:
                _engine = False
    return _engine or None


def _render(page, longest_side: int = 2200):
    import pymupdf

    zoom = min(longest_side / max(page.rect.width, page.rect.height, 1), 4.0)
    return page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False)


def windows_ocr_page(page) -> str:
    import numpy as np
    from winrt.windows.graphics.imaging import BitmapAlphaMode, BitmapPixelFormat, SoftwareBitmap
    from winrt.windows.storage.streams import DataWriter

    engine = _windows_engine()
    pix = _render(page, 2200)
    rgb = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width, pix.n)[:, :, :3]
    bgra = np.dstack([rgb[:, :, 2], rgb[:, :, 1], rgb[:, :, 0],
                      np.full(rgb.shape[:2], 255, np.uint8)]).tobytes()
    writer = DataWriter()
    writer.write_bytes(bgra)
    bitmap = SoftwareBitmap(BitmapPixelFormat.BGRA8, pix.width, pix.height, BitmapAlphaMode.PREMULTIPLIED)
    bitmap.copy_from_buffer(writer.detach_buffer())

    async def recognise():
        return (await engine.recognize_async(bitmap)).text

    return asyncio.run(recognise())


# --- reading a PDF ---------------------------------------------------------------------------------
def needs_ocr(page) -> bool:
    return len(page.get_text().strip()) < MIN_TEXT_LAYER and bool(page.get_images())


def read_pdf(path: Path, transcript: str | None = None) -> tuple[str, str]:
    """Text of a PDF and how it was obtained: text | ocr | transcript | handwritten | scanned.

    'handwritten' and 'scanned' mean image pages could not be read (yet); only the
    real text layer, if any, is returned for them.
    """
    import pymupdf

    layer, image_pages = [], []
    with pymupdf.open(path) as doc:
        for i, page in enumerate(doc):
            if i >= config.MAX_PDF_PAGES:
                break
            if needs_ocr(page):
                image_pages.append(i)
            else:
                layer.append(page.get_text())
        if not image_pages:
            return "\n".join(layer), "text"
        if transcript:                                  # done earlier by `deskfind ocr`
            return "\n".join(layer + [transcript]), "transcript"
        if not windows_available():
            return "\n".join(layer), "scanned"
        ocr_parts = []
        for i in image_pages[: config.OCR_MAX_PAGES]:
            try:
                ocr_parts.append(windows_ocr_page(doc[i]))
            except Exception:
                continue
    ocr_text = "\n".join(ocr_parts)
    if real_word_ratio(ocr_text) >= PRINTED_MIN_REAL:
        return "\n".join(layer + [ocr_text]), "ocr"
    return "\n".join(layer), "handwritten"              # don't index OCR noise


# --- local vision model (handwriting) ---------------------------------------------------------------
def vision_models(url: str) -> list[str]:
    """Model ids served at an OpenAI-compatible endpoint, [] if it is not running."""
    try:
        with urllib.request.urlopen(url.rstrip("/") + "/models", timeout=3) as r:
            data = json.load(r)
        return [m["id"] for m in data.get("data", []) if "embed" not in m["id"].lower()]
    except Exception:
        return []


def vision_page(page, url: str, model: str, timeout: float = 300) -> str:
    png = _render(page, 1400).tobytes("png")
    body = {
        "model": model, "temperature": 0, "max_tokens": 2000,
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": VISION_PROMPT},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(png).decode()}},
        ]}],
    }
    req = urllib.request.Request(url.rstrip("/") + "/chat/completions", json.dumps(body).encode(),
                                 {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)["choices"][0]["message"]["content"].strip()


class Paused(RuntimeError):
    """Transcription stopped on purpose; pages already read are kept."""


class LowMemory(Paused):
    pass


def free_memory_gb() -> float | None:
    try:
        import psutil

        return psutil.virtual_memory().available / 2**30
    except Exception:
        return None


def image_pages(path: Path, max_pages: int) -> list[int]:
    """Page numbers that are pictures (no text layer), the ones a vision model has to read."""
    import pymupdf

    with pymupdf.open(path) as doc:
        return [i for i, p in enumerate(doc) if needs_ocr(p)][:max_pages]


def transcribe_pdf(path: Path, url: str, model: str, max_pages: int, progress=None,
                   min_free_gb: float = 1.0, done: dict[int, str] | None = None,
                   on_page=None, should_stop=None) -> str:
    """Handwriting transcript of a PDF's image pages (the text layer is kept separately).

    `done` holds pages read by an earlier, interrupted run: they are skipped. Each new
    page is handed to `on_page(page, text)` as soon as it is read, so stopping loses
    nothing. `should_stop()` returning a reason pauses before the next page.
    """
    import pymupdf

    done = dict(done or {})
    with pymupdf.open(path) as doc:
        pages = [i for i, p in enumerate(doc) if needs_ocr(p)][:max_pages]
        for k, i in enumerate(pages, 1):
            if i not in done:
                reason = should_stop() if should_stop else None
                if reason:
                    raise Paused(reason)
                free = free_memory_gb()
                if free is not None and free < min_free_gb:
                    raise LowMemory(f"only {free:.1f} GB of memory free")
                done[i] = vision_page(doc[i], url, model)
                if on_page:
                    on_page(i, done[i])
            if progress:
                progress(k, len(pages))
    return "\n\n".join(done[i] for i in pages if done.get(i, "").strip())
