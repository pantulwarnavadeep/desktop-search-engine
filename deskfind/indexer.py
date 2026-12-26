# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Navadeep Pantulwar
"""Walk the PC, keep the folder tree, catalogue every file, read documents, notice changes.

Tiers (the same split Windows Search makes between properties and content):
  name tier    every file: name, folder, size, dates (+ a name embedding unless bulk)
  content tier documents deskfind can read: text, keyword index, chunk embeddings, MinHash

Changes found by a scan are matched up so a move or rename is recognised:
  content tier -> same NTFS file ID (os.stat().st_ino) at a new path
  name tier    -> same name, size and modified time at a new path
A recognised move keeps its text and vectors; it is never re-read or re-embedded.
"""
from __future__ import annotations

import os
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from . import config, db as dbm
from .db import norm
from .embedder import get_embedder
from .extract import NotText, extract_text
from .features import (
    card_text, chunks, file_sha256, folder_tail, humanize, minhash_signature, text_hash, words,
)

# Bump when what gets embedded or fingerprinted changes: old entries are rebuilt.
FEATURE_VERSION = "3"


@dataclass
class IndexStats:
    scanned: int = 0
    new: int = 0
    updated: int = 0
    unchanged: int = 0
    moved: int = 0
    removed: int = 0
    errors: int = 0
    name_only: int = 0
    folders: int = 0
    missing_roots: list[str] = field(default_factory=list)
    events: list[tuple[str, str, str | None]] = field(default_factory=list)
    seconds: float = 0.0

    def summary(self) -> str:
        return (f"files {self.scanned:,} | new {self.new:,} | updated {self.updated:,} | "
                f"moved {self.moved:,} | removed {self.removed:,} | unchanged {self.unchanged:,} | "
                f"errors {self.errors} | {self.seconds:.1f}s")


@dataclass
class Item:
    path: str
    name: str
    ext: str
    st: os.stat_result
    folder_id: int
    tier: str
    status: str
    file_ref: int | None = None
    old_id: int | None = None
    root: str = ""


# --- walking ------------------------------------------------------------------------------
def _skip_dir(entry, excluded: list[str]) -> bool:
    name = entry.name
    if name.lower() in config.SKIP_DIRS or name.startswith((".", "$", "~")):
        return True
    try:
        if entry.is_symlink() or (hasattr(entry, "is_junction") and entry.is_junction()):
            return True                      # never follow links: loops and duplicates
    except OSError:
        return True
    p = norm(entry.path)
    return any(p == e or p.startswith(e + "\\") or p.startswith(e + "/") for e in excluded)


def _skip_file(name: str) -> bool:
    low = name.lower()
    return low in config.SKIP_FILES or low.startswith(config.SKIP_FILE_PREFIXES)


def _looks_like_program(files) -> bool:
    """An installed app's folder: an uninstaller, or executables next to their DLLs."""
    exe = dll = 0
    for e in files:
        low = e.name.lower()
        if low.startswith("unins") and low.endswith(".exe"):
            return True
        exe += low.endswith(".exe")
        dll += low.endswith(".dll")
    return exe >= 1 and dll >= 3


def _inside_program(folder: str, root: str) -> bool:
    """Is a folder below `root` part of an installed app? (checks its ancestors)"""
    d = os.path.dirname(folder.rstrip("\\/"))
    while d and _under_or_eq(d, root):
        try:
            with os.scandir(d) as it:
                if _looks_like_program([e for e in it if e.is_file(follow_symlinks=False)]):
                    return True
        except OSError:
            pass
        if norm(d) == norm(root) or os.path.dirname(d) == d:
            break
        d = os.path.dirname(d)
    return False


def walk(top: str, excluded: list[str], with_program_flag: bool = False, in_program: bool = False):
    """Yield (folder, [file DirEntry]) depth-first. DirEntry.stat() is free on Windows.

    with_program_flag=True yields (folder, files, in_program) where in_program marks
    folders inside an installed application (not something a person wrote).
    """
    stack = [(top, in_program)]
    while stack:
        d, in_program = stack.pop()
        try:
            it = os.scandir(d)
        except OSError:                      # access denied, vanished
            continue
        files, subdirs = [], []
        with it:
            for e in it:
                try:
                    if e.is_dir(follow_symlinks=False):
                        if not _skip_dir(e, excluded):
                            subdirs.append(e.path)
                    elif e.is_file(follow_symlinks=False) and not _skip_file(e.name):
                        files.append(e)
                except OSError:
                    continue
        in_program = in_program or _looks_like_program(files)
        yield (d, files, in_program) if with_program_flag else (d, files)
        stack.extend((s, in_program) for s in sorted(subdirs, reverse=True))


def iter_files(root: Path):
    """Every file the indexer would visit under root (used by tests and tools)."""
    for _d, files in walk(str(root), []):
        for e in files:
            yield Path(e.path)


# --- classification -------------------------------------------------------------------------
def _is_secret(name: str, ext: str) -> bool:
    low = name.lower()
    return ext in config.SECRET_EXTS or any(part in low for part in config.SECRET_NAME_PARTS)


def classify(name: str, ext: str, st, bulk_exts: set[str], in_program: bool = False) -> tuple[str, str]:
    if _is_secret(name, ext):
        return "name", "secret"
    if in_program:
        return "name", "bulk" if ext in bulk_exts else "program"
    if getattr(st, "st_file_attributes", 0) & config.CLOUD_ATTRS:
        return ("content" if ext in config.SUPPORTED else "name"), "cloud"
    if ext in config.SUPPORTED:
        return "content", "ok"
    return "name", "bulk" if ext in bulk_exts else "name"


def _created(st) -> float:
    birth = getattr(st, "st_birthtime", None)
    return birth if birth else st.st_ctime


def _names_folders(path: str) -> str:
    return humanize(folder_tail(Path(path), 3).replace(">", " "))


# --- building records -------------------------------------------------------------------------
PDF_STATUS = {"text": "ok", "ocr": "ocr", "transcript": "transcript", "handwritten": "handwritten",
              "scanned": "ok"}
OCR_VERSION = "1"                # bump to give scanned PDFs another try with a better OCR


def _prepare(item: Item, root: str, arrived, include_arrived: bool, transcripts: dict | None = None):
    path = Path(item.path)
    st = item.st
    rec = {
        "path": item.path, "root": root, "folder_id": item.folder_id, "name": item.name,
        "ext": item.ext, "tier": item.tier, "size": st.st_size, "modified": st.st_mtime,
        "created": _created(st), "file_ref": item.file_ref, "indexed_at": time.time(),
        "status": item.status, "error": None, "word_count": 0, "byte_hash": None,
        "text_hash": None, "minhash": None, "preview": None,
    }
    if include_arrived:
        rec["arrived"] = arrived
    text = ""
    if item.tier == "content" and item.status == "ok":
        if st.st_size > config.MAX_FILE_BYTES:
            rec["status"] = "too_big"
        else:
            try:
                rec["byte_hash"] = file_sha256(path)
                if item.ext == ".pdf":
                    from .ocr import read_pdf

                    saved = (transcripts or {}).get(rec["byte_hash"])
                    text, kind = read_pdf(path, saved[1] if saved else None)
                    rec["status"] = PDF_STATUS[kind]
                else:
                    text = extract_text(path)
                text = text[: config.MAX_TEXT_CHARS]
            except NotText:
                rec["status"] = "binary"
            except Exception as err:                 # corrupt, locked, password-protected...
                rec["status"] = "error"
                rec["error"] = f"{type(err).__name__}: {err}"[:300]
        ws = words(text)
        if rec["status"] in ("ok", "ocr", "transcript") and not ws:
            rec["status"] = "empty"                  # e.g. a scanned PDF (needs OCR)
        rec["word_count"] = len(ws)
        rec["text_hash"] = text_hash(ws)
        rec["minhash"] = minhash_signature(ws)
        rec["preview"] = " ".join(text.split()[:60]) or None
    card = None if item.status == "bulk" else card_text(path, text)
    return rec, card, chunks(text), text


def _flush(db, embedder_holder: list, batch: list) -> None:
    if not batch:
        return
    need = [b for b in batch if b[1] is not None or b[2]]
    if need and embedder_holder[0] is None:
        embedder_holder[0] = get_embedder()
    emb = embedder_holder[0]
    cards = [b[1] for b in batch if b[1] is not None]
    card_vecs = iter(emb.encode(cards)) if cards else iter(())
    all_chunks = [c for b in batch for c in b[2]]
    chunk_vecs = emb.encode(all_chunks) if all_chunks else np.zeros((0, 384), np.float32)
    k = 0
    for rec, card, pieces, text in batch:
        vecs = chunk_vecs[k : k + len(pieces)]
        k += len(pieces)
        rec["card_emb"] = next(card_vecs).astype(np.float32).tobytes() if card is not None else None
        if len(pieces):
            mean = vecs.mean(axis=0)
            rec["content_emb"] = (mean / max(np.linalg.norm(mean), 1e-9)).astype(np.float32).tobytes()
        else:
            rec["content_emb"] = None
        fts_name = f"{humanize(Path(rec['path']).stem)} {rec['ext'].lstrip('.')}"
        dbm.save_file(db, rec, [(t, v.astype(np.float32).tobytes()) for t, v in zip(pieces, vecs)],
                      fts_name, text, _names_folders(rec["path"]))
    db.commit()
    batch.clear()


def _under(path: str, root: str) -> bool:
    p, r = norm(path), norm(root)
    return p.startswith(r + "\\") or p.startswith(r + "/")


def _under_or_eq(path: str, scope: str) -> bool:
    return norm(path) == norm(scope) or _under(path, scope)


def _root_for(path: str, roots: list[str]) -> str | None:
    best = None
    for r in roots:
        if _under_or_eq(path, r) and (best is None or len(r) > len(best)):
            best = r
    return best


# --- main entry -------------------------------------------------------------------------------
def index_roots(db, roots, embedder=None, rebuild=False, progress=None, only=None, force=None) -> IndexStats:
    """Scan `roots` (or only the folders in `only`, each inside one of the roots).

    All scopes are walked first and compared in one pass, so a file dragged from one
    scanned folder to another is a move, never a delete followed by an add.
    """
    holder = [embedder]                              # the model loads only if something needs it
    stats = IndexStats()
    started = time.time()
    roots = list(roots)

    model_name = (embedder or get_embedder()).name    # cheap: the model itself loads lazily
    stored_model = dbm.get_meta(db, "embed_model")
    stored_features = dbm.get_meta(db, "feature_version")
    has_files = db.execute("SELECT 1 FROM files LIMIT 1").fetchone() is not None
    if has_files and (stored_model != model_name or stored_features != FEATURE_VERSION):
        rebuild = True                               # old vectors are incompatible
    dbm.set_meta(db, "embed_model", model_name)
    dbm.set_meta(db, "feature_version", FEATURE_VERSION)

    excluded = [norm(e) for e in dbm.excludes(db)]
    own = {norm(r[2]) for r in db.execute("PRAGMA database_list") if r[2]}
    own |= {o + "-wal" for o in own} | {o + "-shm" for o in own} | {o + "-journal" for o in own}
    # id, path, size, modified, tier, file_ref, name, folder_id, status, ext, byte_hash
    known_all = {
        norm(r[1]): r for r in db.execute(
            "SELECT id, path, size, modified, tier, file_ref, name, folder_id, status, ext, byte_hash FROM files")
    }
    transcripts = dbm.transcripts(db)
    force = {norm(p) for p in (force or ())}
    # A transcript saved by an interrupted `deskfind ocr` is picked up by any later scan.
    force |= {k for k, v in known_all.items() if v[8] == "handwritten" and v[10] in transcripts}
    # Scanned PDFs indexed before OCR existed (or with an older OCR) get one more try.
    from .ocr import windows_available

    ocr_retry = not only and dbm.get_meta(db, "ocr_version") != OCR_VERSION and windows_available()
    if ocr_retry:
        force |= {k for k, v in known_all.items() if v[9] == ".pdf" and v[8] in ("empty", "handwritten")}
    fcache = dbm.folder_map(db)
    if only:
        scopes = [(p, _root_for(p, roots)) for p in only]
        scopes = [(p, r) for p, r in scopes if r]
    else:
        scopes = [(r, r) for r in roots]
    now = time.time()
    log_events = {r: dbm.root_scanned(db, r) for _, r in scopes}   # first scan: no "added" flood

    def folder_id(d: str, root: str) -> int:
        key = norm(d)
        if key in fcache:
            return fcache[key]
        parent = os.path.dirname(d.rstrip("\\/")) or d
        parent_id = None if key == norm(root) or norm(parent) == key else folder_id(parent, root)
        stats.folders += 1
        return dbm.ensure_folder(db, fcache, d, parent_id, root)

    # 1. Walk every scope.
    seen: set[str] = set()
    seen_dirs: dict[str, set[str]] = {}
    in_scope: dict[str, tuple] = {}
    new_items: list[Item] = []
    changed_items: list[Item] = []
    walked: list[tuple[str, str]] = []
    for scan, root in scopes:
        if not os.path.isdir(root):                  # unplugged drive: keep its entries
            stats.missing_roots.append(root)
            continue
        walked.append((scan, root))
        in_scope.update({k: v for k, v in known_all.items() if _under_or_eq(k, scan)})
        dirs = seen_dirs.setdefault(scan, set())
        if not os.path.isdir(scan):
            continue                                 # the folder itself was deleted or moved away
        start_flag = scan != root and _inside_program(scan, root)
        for d, entries, in_program in walk(scan, excluded, with_program_flag=True, in_program=start_flag):
            fid = folder_id(d, root)
            dirs.add(norm(d))
            exts = [os.path.splitext(e.name)[1].lower() for e in entries]
            counts = Counter(x for x in exts if in_program or x not in config.SUPPORTED)
            bulk = {x for x, n in counts.items() if n > config.BULK_THRESHOLD}
            for e, ext in zip(entries, exts):
                key = norm(e.path)
                if key in own or key in seen:        # never index the index; overlapping scopes
                    continue
                try:
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    stats.errors += 1
                    continue
                seen.add(key)
                stats.scanned += 1
                tier, status = classify(e.name, ext, st, bulk, in_program)
                old = known_all.get(key)
                if (old and not rebuild and key not in force and old[2] == st.st_size
                        and abs((old[3] or 0) - st.st_mtime) < 1e-6 and old[4] == tier):
                    stats.unchanged += 1
                    continue
                item = Item(e.path, e.name, ext, st, fid, tier, status, old_id=old[0] if old else None)
                item.root = root
                (changed_items if old else new_items).append(item)
                if progress and stats.scanned % 5000 == 0:
                    stats.seconds = time.time() - started
                    progress(stats)

    for item in new_items + changed_items:           # NTFS file IDs survive moves and renames
        try:
            item.file_ref = os.stat(item.path).st_ino or None
        except OSError:
            pass

    # 2. Match vanished paths with new paths: a move or rename, not delete + add.
    missing = {k: v for k, v in in_scope.items() if k not in seen}
    by_ref = {v[5]: k for k, v in missing.items() if v[5]}
    by_sig = {(v[6].lower(), v[2], round(v[3] or 0, 3)): k for k, v in missing.items()}
    # A file may also have come from a folder this (partial) scan did not look at.
    outside_ref = {v[5]: k for k, v in known_all.items() if v[5] and k not in in_scope} if only else {}
    still_new: list[Item] = []
    for item in new_items:
        k = None
        if item.file_ref and item.file_ref in by_ref:
            k = by_ref.pop(item.file_ref)
        elif item.file_ref and item.file_ref in outside_ref:
            cand = outside_ref.pop(item.file_ref)
            if not os.path.lexists(known_all[cand][1]):
                k = cand
                missing[k] = known_all[k]
        if k is None:                                # no file ID (FAT drive, copied back): name+size+date
            k = by_sig.pop((item.name.lower(), item.st.st_size, round(item.st.st_mtime, 3)), None)
        if k is None or k not in missing:
            still_new.append(item)
            continue
        old = missing.pop(k)
        action = "renamed" if old[7] == item.folder_id else "moved"
        fts_name = f"{humanize(Path(item.path).stem)} {item.ext.lstrip('.')}"
        dbm.move_file(db, old[0], item.path, item.name, item.folder_id, item.root, fts_name,
                      _names_folders(item.path), now if action == "moved" else None)
        dbm.add_event(db, action, item.path, old[0], old[1], item.folder_id, now)
        stats.events.append((action, item.path, old[1]))
        stats.moved += 1
        if old[2] != item.st.st_size or abs((old[3] or 0) - item.st.st_mtime) > 1e-6 or old[4] != item.tier:
            item.old_id = old[0]
            changed_items.append(item)               # moved and edited: re-read at the new path

    if missing:
        for k, v in missing.items():
            if log_events.get(_root_for(v[1], roots) or "", True):
                dbm.add_event(db, "deleted", v[1], v[0], None, v[7], now)
                stats.events.append(("deleted", v[1], None))
        dbm.delete_files(db, [v[0] for v in missing.values()])
        stats.removed += len(missing)
    changed = bool(stats.moved or missing)

    # 3. Read and embed what is new or changed.
    batch: list = []
    for item, is_new in [(i, True) for i in still_new] + [(i, False) for i in changed_items]:
        logged = log_events.get(item.root, False)
        prepared = _prepare(item, item.root, now if (is_new and logged) else None, include_arrived=is_new,
                            transcripts=transcripts)
        status = prepared[0]["status"]
        stats.errors += status == "error"
        stats.name_only += item.tier == "name"
        if is_new:
            stats.new += 1
        else:
            stats.updated += 1
        if logged and (is_new or (item.tier == "content" and norm(item.path) not in force)):
            action = "added" if is_new else "modified"
            dbm.add_event(db, action, item.path, item.old_id, None, item.folder_id, now)
            stats.events.append((action, item.path, None))
        batch.append(prepared)
        changed = True
        limit = config.BATCH_FILES if (prepared[2] or item.tier == "content") else 512
        if len(batch) >= limit:
            _flush(db, holder, batch)
            if progress:
                stats.seconds = time.time() - started
                progress(stats)
    _flush(db, holder, batch)

    # 4. Forget folders that are gone; remember which roots have had their first scan.
    for scan, root in walked:
        dbm.delete_folders_under(db, scan, seen_dirs.get(scan, set()))
        if scan == root:
            dbm.mark_scanned(db, root)
    if ocr_retry and walked:
        dbm.set_meta(db, "ocr_version", OCR_VERSION)
    if changed:
        dbm.prune_events(db)
        dbm.bump_version(db)
    db.commit()
    stats.seconds = time.time() - started
    if progress:
        progress(stats)
    return stats
