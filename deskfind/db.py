# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Navadeep Pantulwar
"""SQLite storage.

files    one row per file on the PC (name tier) or per readable document (content tier)
folders  the folder tree (parent_id), so a file always knows where it sits
events   what happened when: added / moved / renamed / modified / deleted
chunks   embedded pieces of document text
fts      keyword index (porter stemming) over names and document text
names    trigram index over file and folder names: fast substring matches
"""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

SCHEMA_VERSION = "2"

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta  (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS roots (path TEXT PRIMARY KEY, added REAL, scanned_at REAL);
CREATE TABLE IF NOT EXISTS folders (
    id        INTEGER PRIMARY KEY,
    path      TEXT UNIQUE NOT NULL,
    parent_id INTEGER,
    name      TEXT NOT NULL,
    root      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_folders_parent ON folders(parent_id);
CREATE TABLE IF NOT EXISTS files (
    id          INTEGER PRIMARY KEY,
    path        TEXT UNIQUE NOT NULL,
    root        TEXT NOT NULL,
    folder_id   INTEGER,
    name        TEXT NOT NULL,
    ext         TEXT NOT NULL,
    tier        TEXT NOT NULL,  -- content: text is read | name: name and dates only
    size        INTEGER,
    modified    REAL,           -- "saved" time
    created     REAL,           -- Windows creation time (a copy or download gets a new one)
    arrived     REAL,           -- when deskfind saw it appear in its current folder
    file_ref    INTEGER,        -- NTFS file ID: survives renames and moves on one drive
    indexed_at  REAL,
    status      TEXT,           -- ok | empty | error | cloud | too_big | binary | name | bulk
    error       TEXT,
    word_count  INTEGER,
    byte_hash   TEXT,
    text_hash   TEXT,
    minhash     BLOB,
    card_emb    BLOB,           -- meaning of name + folder (+ opening text)
    content_emb BLOB,           -- mean meaning of the whole text
    preview     TEXT
);
CREATE INDEX IF NOT EXISTS idx_files_modified  ON files(modified);
CREATE INDEX IF NOT EXISTS idx_files_folder    ON files(folder_id);
CREATE INDEX IF NOT EXISTS idx_files_size      ON files(size);
CREATE INDEX IF NOT EXISTS idx_files_byte_hash ON files(byte_hash);
CREATE INDEX IF NOT EXISTS idx_files_text_hash ON files(text_hash);
CREATE INDEX IF NOT EXISTS idx_files_ref       ON files(file_ref);
-- OCR / handwriting transcripts, keyed by the file's bytes: a moved or copied scan
-- never needs reading again, and a schema rebuild keeps them (they are slow to make).
CREATE TABLE IF NOT EXISTS transcripts (
    byte_hash TEXT PRIMARY KEY,
    method    TEXT NOT NULL,
    text      TEXT NOT NULL,
    created   REAL NOT NULL
);
-- Pages of a transcription still in progress: a run that stops (you came back, low
-- memory) resumes at the next page. Cleared once the whole file is in `transcripts`.
CREATE TABLE IF NOT EXISTS transcript_pages (
    byte_hash TEXT NOT NULL,
    page      INTEGER NOT NULL,
    method    TEXT NOT NULL,
    text      TEXT NOT NULL,
    created   REAL NOT NULL,
    PRIMARY KEY (byte_hash, page)
);

-- "Look inside": every page of files someone looked into, keyed by the file's bytes, so
-- asking again is instant and a changed file is read afresh. Kept across index rebuilds.
CREATE TABLE IF NOT EXISTS deep_files (
    byte_hash TEXT PRIMARY KEY,
    pages     INTEGER NOT NULL,
    read_at   REAL NOT NULL,
    used      REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS deep_pages (
    byte_hash TEXT NOT NULL,
    page      INTEGER NOT NULL,
    label     TEXT NOT NULL,
    text      TEXT NOT NULL,
    source    TEXT NOT NULL,
    PRIMARY KEY (byte_hash, page)
);
CREATE TABLE IF NOT EXISTS events (
    id        INTEGER PRIMARY KEY,
    time      REAL NOT NULL,
    action    TEXT NOT NULL,    -- added | moved | renamed | modified | deleted
    file_id   INTEGER,
    path      TEXT NOT NULL,
    old_path  TEXT,
    folder_id INTEGER
);
CREATE INDEX IF NOT EXISTS idx_events_time ON events(time);
CREATE TABLE IF NOT EXISTS chunks (
    file_id INTEGER NOT NULL,
    idx     INTEGER NOT NULL,
    text    TEXT NOT NULL,
    emb     BLOB NOT NULL,
    PRIMARY KEY (file_id, idx)
);
CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(
    name, content, tokenize = 'porter unicode61 remove_diacritics 2'
);
CREATE VIRTUAL TABLE IF NOT EXISTS names USING fts5(
    name, folders, tokenize = 'trigram'
);
"""

_DATA_TABLES = ["files", "folders", "events", "chunks", "fts", "names"]


def connect(path: Path) -> sqlite3.Connection:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(path), timeout=30)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")
    db.execute("PRAGMA busy_timeout=30000")        # the watcher and a chat may share the file
    _migrate(db)
    db.executescript(SCHEMA)
    set_meta(db, "schema_version", SCHEMA_VERSION)
    db.commit()
    return db


_KEEP_META = ("excludes", "vision_url", "vision_model", "ocr_auto", "ocr_auto_scope", "ocr_auto_owned",
              "tray_hotkey", "voice_language")


def _migrate(db) -> None:
    """The index is a cache of the disk: on a format change, drop it and keep the folder list."""
    has_meta = db.execute("SELECT 1 FROM sqlite_master WHERE name = 'meta'").fetchone()
    if not has_meta:
        return
    version = get_meta(db, "schema_version")
    if version == SCHEMA_VERSION:
        return
    roots_ = []
    if db.execute("SELECT 1 FROM sqlite_master WHERE name = 'roots'").fetchone():
        roots_ = [r[0] for r in db.execute("SELECT path FROM roots")]
    keep = {k: get_meta(db, k) for k in _KEEP_META if get_meta(db, k) is not None}   # user settings
    for t in _DATA_TABLES + ["roots"]:
        db.execute(f"DROP TABLE IF EXISTS {t}")
    db.execute("DELETE FROM meta")
    db.executescript(SCHEMA)
    for r in roots_:
        db.execute("INSERT OR IGNORE INTO roots (path, added) VALUES (?, ?)", (r, time.time()))
    for k, v in keep.items():
        set_meta(db, k, v)
    set_meta(db, "rebuilt_from", version or "?")
    db.commit()


# --- meta ---------------------------------------------------------------------------
def get_meta(db, key, default=None):
    row = db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else default


def set_meta(db, key, value) -> None:
    db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, str(value)))


def bump_version(db) -> None:
    """Lets a running Searcher notice the index changed and reload."""
    set_meta(db, "index_version", int(get_meta(db, "index_version", 0)) + 1)


def excludes(db) -> list[str]:
    return json.loads(get_meta(db, "excludes", "[]"))


def set_excludes(db, paths: list[str]) -> None:
    set_meta(db, "excludes", json.dumps(sorted(set(paths), key=str.lower)))
    db.commit()


# --- roots ----------------------------------------------------------------------------
def add_root(db, root: str) -> None:
    db.execute("INSERT OR IGNORE INTO roots (path, added) VALUES (?, ?)", (root, time.time()))
    db.commit()


def roots(db) -> list[str]:
    return [r[0] for r in db.execute("SELECT path FROM roots ORDER BY path")]


def root_scanned(db, root: str) -> bool:
    row = db.execute("SELECT scanned_at FROM roots WHERE path = ?", (root,)).fetchone()
    return bool(row and row[0])


def mark_scanned(db, root: str) -> None:
    db.execute("UPDATE roots SET scanned_at = ? WHERE path = ?", (time.time(), root))


def remove_root(db, root: str) -> int:
    ids = [r[0] for r in db.execute("SELECT id FROM files WHERE root = ?", (root,))]
    delete_files(db, ids)
    db.execute("DELETE FROM folders WHERE root = ?", (root,))
    db.execute("DELETE FROM roots WHERE path = ?", (root,))
    bump_version(db)
    db.commit()
    return len(ids)


# --- folders ----------------------------------------------------------------------------
def norm(path: str) -> str:
    """Case- and trailing-slash-insensitive key: 'C:\\' and 'c:' are the same folder."""
    return path.lower().rstrip("\\/")


def folder_map(db) -> dict[str, int]:
    return {norm(p): i for i, p in db.execute("SELECT id, path FROM folders")}


def ensure_folder(db, cache: dict[str, int], path: str, parent_id: int | None, root: str) -> int:
    key = norm(path)
    if key in cache:
        return cache[key]
    name = Path(path).name or path.rstrip("\\/")
    cur = db.execute("INSERT INTO folders (path, parent_id, name, root) VALUES (?, ?, ?, ?)",
                     (path, parent_id, name, root))
    cache[key] = cur.lastrowid
    return cur.lastrowid


def subtree(db, folder_ids) -> set[int]:
    ids = list(folder_ids)
    if not ids:
        return set()
    marks = ",".join("?" * len(ids))
    rows = db.execute(
        f"WITH RECURSIVE sub(id) AS (SELECT id FROM folders WHERE id IN ({marks}) "
        "UNION SELECT f.id FROM folders f JOIN sub ON f.parent_id = sub.id) SELECT id FROM sub", ids)
    return {r[0] for r in rows}


def delete_folders_under(db, scope: str, keep: set[str]) -> None:
    """Forget folders under `scope` that the last walk did not see (`keep` holds norm() keys)."""
    prefix = norm(scope)
    for fid, path in db.execute("SELECT id, path FROM folders").fetchall():
        p = norm(path)
        if (p == prefix or p.startswith(prefix + "\\") or p.startswith(prefix + "/")) and p not in keep:
            db.execute("DELETE FROM folders WHERE id = ?", (fid,))


# --- files ------------------------------------------------------------------------------
def delete_files(db, ids) -> None:
    for i in ids:
        db.execute("DELETE FROM chunks WHERE file_id = ?", (i,))
        db.execute("DELETE FROM fts WHERE rowid = ?", (i,))
        db.execute("DELETE FROM names WHERE rowid = ?", (i,))
        db.execute("DELETE FROM files WHERE id = ?", (i,))


def save_file(db, rec: dict, chunk_rows: list[tuple[str, bytes]], fts_name: str, fts_text: str,
              names_folders: str) -> int:
    """Insert or replace one file and everything derived from it."""
    old = db.execute("SELECT id FROM files WHERE path = ?", (rec["path"],)).fetchone()
    cols = list(rec)
    if old:
        file_id = old[0]
        db.execute(
            f"UPDATE files SET {', '.join(c + ' = ?' for c in cols)} WHERE id = ?",
            [rec[c] for c in cols] + [file_id],
        )
        db.execute("DELETE FROM chunks WHERE file_id = ?", (file_id,))
        db.execute("DELETE FROM fts WHERE rowid = ?", (file_id,))
        db.execute("DELETE FROM names WHERE rowid = ?", (file_id,))
    else:
        cur = db.execute(
            f"INSERT INTO files ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
            [rec[c] for c in cols],
        )
        file_id = cur.lastrowid
    db.executemany(
        "INSERT INTO chunks (file_id, idx, text, emb) VALUES (?, ?, ?, ?)",
        [(file_id, i, t, e) for i, (t, e) in enumerate(chunk_rows)],
    )
    db.execute("INSERT INTO fts (rowid, name, content) VALUES (?, ?, ?)", (file_id, fts_name, fts_text))
    db.execute("INSERT INTO names (rowid, name, folders) VALUES (?, ?, ?)", (file_id, rec["name"], names_folders))
    return file_id


def move_file(db, file_id: int, path: str, name: str, folder_id: int, root: str,
              fts_name: str, names_folders: str, arrived: float) -> None:
    """A rename or move: same file, new place. Text, vectors and fingerprints are kept."""
    db.execute("UPDATE files SET path = ?, name = ?, folder_id = ?, root = ?, arrived = COALESCE(?, arrived) WHERE id = ?",
               (path, name, folder_id, root, arrived, file_id))
    content = db.execute("SELECT content FROM fts WHERE rowid = ?", (file_id,)).fetchone()
    db.execute("DELETE FROM fts WHERE rowid = ?", (file_id,))
    db.execute("INSERT INTO fts (rowid, name, content) VALUES (?, ?, ?)",
               (file_id, fts_name, content[0] if content else ""))
    db.execute("DELETE FROM names WHERE rowid = ?", (file_id,))
    db.execute("INSERT INTO names (rowid, name, folders) VALUES (?, ?, ?)", (file_id, name, names_folders))


def transcripts(db) -> dict[str, tuple[str, str]]:
    return {h: (m, t) for h, m, t in db.execute("SELECT byte_hash, method, text FROM transcripts")}


def save_transcript(db, byte_hash: str, method: str, text: str) -> None:
    db.execute("INSERT OR REPLACE INTO transcripts (byte_hash, method, text, created) VALUES (?, ?, ?, ?)",
               (byte_hash, method, text, time.time()))


def transcript_pages(db, byte_hash: str) -> dict[int, str]:
    return dict(db.execute("SELECT page, text FROM transcript_pages WHERE byte_hash = ?", (byte_hash,)))


def save_transcript_page(db, byte_hash: str, page: int, method: str, text: str) -> None:
    db.execute("INSERT OR REPLACE INTO transcript_pages (byte_hash, page, method, text, created) "
               "VALUES (?, ?, ?, ?, ?)", (byte_hash, page, method, text, time.time()))


def finish_transcript(db, byte_hash: str, method: str, text: str) -> None:
    """The whole file is done: keep one transcript, drop the per-page pieces."""
    save_transcript(db, byte_hash, method, text)
    db.execute("DELETE FROM transcript_pages WHERE byte_hash = ?", (byte_hash,))


def add_event(db, action: str, path: str, file_id: int | None = None, old_path: str | None = None,
              folder_id: int | None = None, when: float | None = None) -> None:
    db.execute("INSERT INTO events (time, action, file_id, path, old_path, folder_id) VALUES (?, ?, ?, ?, ?, ?)",
               (when or time.time(), action, file_id, path, old_path, folder_id))


def prune_events(db, keep_days: int = 180) -> None:
    db.execute("DELETE FROM events WHERE time < ?", (time.time() - keep_days * 86400,))
