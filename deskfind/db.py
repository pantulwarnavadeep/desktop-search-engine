# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Navadeep Pantulwar
"""SQLite storage: file metadata + fingerprints, chunk embeddings and a full-text index."""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path

SCHEMA_VERSION = "1"

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta  (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS roots (path TEXT PRIMARY KEY, added REAL);
CREATE TABLE IF NOT EXISTS files (
    id          INTEGER PRIMARY KEY,
    path        TEXT UNIQUE NOT NULL,
    root        TEXT NOT NULL,
    name        TEXT NOT NULL,
    ext         TEXT NOT NULL,
    size        INTEGER,
    modified    REAL,          -- "saved" time
    created     REAL,          -- Windows creation time (a copy gets a new one)
    indexed_at  REAL,
    status      TEXT,          -- ok | empty | error | cloud | too_big
    error       TEXT,
    word_count  INTEGER,
    byte_hash   TEXT,
    text_hash   TEXT,
    minhash     BLOB,
    card_emb    BLOB,          -- meaning of name + folder + opening text
    content_emb BLOB,          -- mean meaning of the whole text
    preview     TEXT
);
CREATE INDEX IF NOT EXISTS idx_files_modified  ON files(modified);
CREATE INDEX IF NOT EXISTS idx_files_root      ON files(root);
CREATE INDEX IF NOT EXISTS idx_files_byte_hash ON files(byte_hash);
CREATE INDEX IF NOT EXISTS idx_files_text_hash ON files(text_hash);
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
"""


def connect(path: Path) -> sqlite3.Connection:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(path))
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")
    db.executescript(SCHEMA)
    if get_meta(db, "schema_version") is None:
        set_meta(db, "schema_version", SCHEMA_VERSION)
    db.commit()
    return db


def get_meta(db, key, default=None):
    row = db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else default


def set_meta(db, key, value) -> None:
    db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, str(value)))


def bump_version(db) -> None:
    """Lets a running Searcher notice the index changed and reload."""
    set_meta(db, "index_version", int(get_meta(db, "index_version", 0)) + 1)


def add_root(db, root: str) -> None:
    db.execute("INSERT OR IGNORE INTO roots (path, added) VALUES (?, ?)", (root, time.time()))
    db.commit()


def roots(db) -> list[str]:
    return [r[0] for r in db.execute("SELECT path FROM roots ORDER BY path")]


def remove_root(db, root: str) -> int:
    ids = [r[0] for r in db.execute("SELECT id FROM files WHERE root = ?", (root,))]
    delete_files(db, ids)
    db.execute("DELETE FROM roots WHERE path = ?", (root,))
    bump_version(db)
    db.commit()
    return len(ids)


def delete_files(db, ids) -> None:
    for i in ids:
        db.execute("DELETE FROM chunks WHERE file_id = ?", (i,))
        db.execute("DELETE FROM fts WHERE rowid = ?", (i,))
        db.execute("DELETE FROM files WHERE id = ?", (i,))


def save_file(db, rec: dict, chunk_rows: list[tuple[str, bytes]], fts_name: str, fts_text: str) -> int:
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
    return file_id
