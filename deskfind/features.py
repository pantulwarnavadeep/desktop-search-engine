# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Navadeep Pantulwar
"""Fingerprints that let us recognise the same document in different disguises.

byte_hash  -> identical file (a copy in Downloads)
text_hash  -> identical words (a .docx and the .pdf exported from it)
minhash    -> mostly the same words (an edited version, a friend's copy)
embeddings -> same meaning (computed in embedder.py)
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

import numpy as np
from datasketch import MinHash

from . import config

_WORD = re.compile(r"\w+")
_CAMEL = re.compile(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Za-z])(?=\d)|(?<=\d)(?=[A-Za-z])")


def words(text: str) -> list[str]:
    return _WORD.findall(text.lower())


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def text_hash(ws: list[str]) -> str | None:
    if len(ws) < config.MIN_WORDS_FOR_FINGERPRINT:
        return None
    return hashlib.sha256(" ".join(ws).encode()).hexdigest()


def minhash_signature(ws: list[str]) -> bytes | None:
    if len(ws) < config.MIN_WORDS_FOR_FINGERPRINT:
        return None
    k = config.SHINGLE_SIZE
    shingles = list({" ".join(ws[i : i + k]).encode() for i in range(len(ws) - k + 1)})
    mh = MinHash(num_perm=config.NUM_PERM, seed=1)
    # update_batch builds a (shingles x permutations) array: feed it in slices so a
    # million-word file needs a few MB, not gigabytes. The signature is identical.
    for i in range(0, len(shingles), 4096):
        mh.update_batch(shingles[i : i + 4096])
    return mh.hashvalues.astype(np.uint64).tobytes()


def humanize(stem: str) -> str:
    """'DBMS_LabManual-Exp6' -> 'DBMS Lab Manual Exp 6' so names match spoken words."""
    s = re.sub(r"[_\-.+]+", " ", stem)
    s = _CAMEL.sub(" ", s)
    return re.sub(r"\s+", " ", s).strip()


def folder_tail(path: Path, depth: int = 3) -> str:
    parts = [p for p in path.parent.parts if not p.endswith((":\\", ":/", "/", "\\"))]
    return " > ".join(parts[-depth:])


def card_text(path: Path, text: str) -> str:
    """What the file *is*: its name, where it lives and how it starts."""
    head = " ".join(text.split()[: config.CARD_HEAD_WORDS])
    return f"{humanize(path.stem)} | folder: {folder_tail(path)} | {head}"


def name_text(path: Path) -> str:
    return f"{humanize(path.stem)} {folder_tail(path, 2).replace('>', ' ')}".lower()


def chunks(text: str) -> list[str]:
    toks = text.split()
    size = config.CHUNK_WORDS
    out = [" ".join(toks[i : i + size]) for i in range(0, len(toks), size)]
    return out[: config.MAX_CHUNKS]


_COPY_SUFFIXES = (
    re.compile(r"\s*\(\d+\)$"),                                  # "name (1)"
    re.compile(r"\s*-\s*copy$"),                                 # "name - Copy"
    re.compile(r"[\s_\-]+(final|new|v\d+|updated|edited|copy)$"),  # "name_final_v2"
)


def copy_stem(stem: str) -> str:
    """'Lab Manual (1)', 'Copy of lab_manual', 'lab-manual_final_v2' -> 'lab manual'."""
    s = re.sub(r"^copy of\s+", "", stem.lower().strip())
    previous = None
    while previous != s:
        previous = s
        for pattern in _COPY_SUFFIXES:
            s = pattern.sub("", s).strip()
    return humanize(s).lower()
