# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Navadeep Pantulwar
"""Walk folders, extract text, fingerprint and embed changed files, drop deleted ones."""
from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from . import config, db as dbm
from .embedder import get_embedder
from .extract import extract_text
from .features import (
    card_text, chunks, file_sha256, humanize, minhash_signature, text_hash, words,
)


# Bump when what gets embedded or fingerprinted changes: old entries are rebuilt.
FEATURE_VERSION = "2"


@dataclass
class IndexStats:
    scanned: int = 0
    new: int = 0
    updated: int = 0
    unchanged: int = 0
    removed: int = 0
    errors: int = 0
    metadata_only: int = 0
    missing_roots: list[str] = field(default_factory=list)
    seconds: float = 0.0

    def summary(self) -> str:
        s = (f"scanned {self.scanned} | new {self.new} | updated {self.updated} | "
             f"unchanged {self.unchanged} | removed {self.removed} | "
             f"name-only {self.metadata_only} | errors {self.errors}")
        return s + f" | {self.seconds:.1f}s"


def iter_files(root: Path):
    for dirpath, dirnames, filenames in os.walk(root, onerror=lambda err: None):
        dirnames[:] = [
            d for d in dirnames
            if d.lower() not in config.SKIP_DIRS and not d.startswith((".", "$", "~"))
        ]
        for name in filenames:
            if name.startswith(("~$", ".")):          # Word lock files, hidden files
                continue
            if os.path.splitext(name)[1].lower() in config.SUPPORTED:
                yield Path(dirpath, name)


def _created(st) -> float:
    birth = getattr(st, "st_birthtime", None)
    return birth if birth else st.st_ctime


def _prepare(path: Path, root: str, st):
    rec = {
        "path": str(path), "root": root, "name": path.name, "ext": path.suffix.lower(),
        "size": st.st_size, "modified": st.st_mtime, "created": _created(st),
        "indexed_at": time.time(), "status": "ok", "error": None, "word_count": 0,
        "byte_hash": None, "text_hash": None, "minhash": None, "preview": None,
    }
    text = ""
    if getattr(st, "st_file_attributes", 0) & config.CLOUD_ATTRS:
        rec["status"] = "cloud"                      # don't trigger a OneDrive download
    elif st.st_size > config.MAX_FILE_BYTES:
        rec["status"] = "too_big"
    else:
        try:
            rec["byte_hash"] = file_sha256(path)
            text = extract_text(path)
        except Exception as err:                     # corrupt, locked, password-protected...
            rec["status"] = "error"
            rec["error"] = f"{type(err).__name__}: {err}"[:300]
            text = ""
    ws = words(text)
    if rec["status"] == "ok" and not ws:
        rec["status"] = "empty"                      # e.g. a scanned PDF (needs OCR)
    rec["word_count"] = len(ws)
    rec["text_hash"] = text_hash(ws)
    rec["minhash"] = minhash_signature(ws)
    rec["preview"] = " ".join(text.split()[:60]) or None
    return rec, card_text(path, text), chunks(text), text


def _flush(db, embedder, batch) -> None:
    if not batch:
        return
    card_vecs = embedder.encode([b[1] for b in batch])
    all_chunks = [c for b in batch for c in b[2]]
    chunk_vecs = embedder.encode(all_chunks)
    k = 0
    for (rec, _card, pieces, text), card_vec in zip(batch, card_vecs):
        vecs = chunk_vecs[k : k + len(pieces)]
        k += len(pieces)
        rec["card_emb"] = card_vec.astype(np.float32).tobytes()
        if len(pieces):
            mean = vecs.mean(axis=0)
            rec["content_emb"] = (mean / max(np.linalg.norm(mean), 1e-9)).astype(np.float32).tobytes()
        else:
            rec["content_emb"] = None
        fts_name = f"{humanize(Path(rec['path']).stem)} {rec['ext'].lstrip('.')}"
        dbm.save_file(
            db, rec, [(t, v.astype(np.float32).tobytes()) for t, v in zip(pieces, vecs)],
            fts_name, text,
        )
    db.commit()
    batch.clear()


def _under(path: str, root: str) -> bool:
    root = root.rstrip("\\/")
    return path.lower().startswith(root.lower() + os.sep) or path.lower().startswith(root.lower() + "/")


def index_roots(db, roots, embedder=None, rebuild=False, progress=None) -> IndexStats:
    embedder = embedder or get_embedder()
    stats = IndexStats()
    started = time.time()

    stored_model = dbm.get_meta(db, "embed_model")
    stored_features = dbm.get_meta(db, "feature_version")
    has_files = db.execute("SELECT 1 FROM files LIMIT 1").fetchone() is not None
    if has_files and (stored_model != embedder.name or stored_features != FEATURE_VERSION):
        rebuild = True                               # old vectors are incompatible
    dbm.set_meta(db, "embed_model", embedder.name)
    dbm.set_meta(db, "feature_version", FEATURE_VERSION)

    all_known = {
        row[0]: row[1:]
        for row in db.execute("SELECT path, id, size, modified FROM files")
    }
    changed = False
    for root in roots:
        root_path = Path(root)
        if not root_path.is_dir():                   # unplugged drive: keep its entries
            stats.missing_roots.append(root)
            continue
        known = {p: v for p, v in all_known.items() if _under(p, root)}
        seen: set[str] = set()
        batch: list = []
        for path in iter_files(root_path):
            sp = str(path)
            try:
                st = os.stat(path)
            except OSError:
                stats.errors += 1
                continue
            seen.add(sp)
            stats.scanned += 1
            old = known.get(sp)
            if old and not rebuild and old[1] == st.st_size and abs((old[2] or 0) - st.st_mtime) < 1e-6:
                stats.unchanged += 1
            else:
                item = _prepare(path, root, st)
                status = item[0]["status"]
                stats.errors += status == "error"
                stats.metadata_only += status in {"cloud", "too_big"}
                if old:
                    stats.updated += 1
                else:
                    stats.new += 1
                batch.append(item)
                changed = True
                if len(batch) >= config.BATCH_FILES:
                    _flush(db, embedder, batch)
            if progress and stats.scanned % 25 == 0:
                stats.seconds = time.time() - started
                progress(stats)
        _flush(db, embedder, batch)
        gone = [v[0] for p, v in known.items() if p not in seen]
        if gone:
            dbm.delete_files(db, gone)
            stats.removed += len(gone)
            changed = True
    if changed:
        dbm.bump_version(db)
    db.commit()
    stats.seconds = time.time() - started
    if progress:
        progress(stats)
    return stats
