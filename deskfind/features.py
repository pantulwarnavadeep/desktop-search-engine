# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Navadeep Pantulwar
"""Fingerprints that let us recognise the same document in different disguises.

byte_hash  -> identical file (a copy in Downloads)
text_hash  -> identical words (a .docx and the .pdf exported from it)
minhash    -> mostly the same words (an edited version, a friend's copy)
embeddings -> same meaning (computed in embedder.py)
"""
from __future__ import annotations

import functools
import hashlib
import re
from pathlib import Path

import numpy as np

from . import config

# MinHash exactly as datasketch.MinHash(num_perm, seed).update_batch computes it (CPU path),
# so signatures stored by earlier versions still compare equal. Kept here because importing
# datasketch loads scipy, ~75 MB the installed app would carry for nothing.
_MERSENNE = np.uint64((1 << 61) - 1)
_MAX_HASH = np.uint64((1 << 32) - 1)


@functools.lru_cache(maxsize=4)
def _permutations(num_perm: int, seed: int) -> tuple[np.ndarray, np.ndarray]:
    gen = np.random.RandomState(seed)
    a, b = np.array([(gen.randint(1, _MERSENNE, dtype=np.uint64), gen.randint(0, _MERSENNE, dtype=np.uint64))
                     for _ in range(num_perm)], dtype=np.uint64).T
    return a, b


def _minhash(items: list[bytes], num_perm: int, seed: int = 1, batch: int = 4096) -> np.ndarray:
    a, b = _permutations(num_perm, seed)
    values = np.full(num_perm, _MAX_HASH, dtype=np.uint64)
    # In slices: (items x permutations) for a million-word file would need gigabytes.
    for i in range(0, len(items), batch):
        hv = np.array([int.from_bytes(hashlib.sha1(x).digest()[:4], "little") for x in items[i : i + batch]],
                      dtype=np.uint64, ndmin=2).T
        phv = np.bitwise_and((hv * a + b) % _MERSENNE, _MAX_HASH)
        values = np.minimum(values, phv.min(axis=0))
    return values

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
    return _minhash(shingles, config.NUM_PERM).tobytes()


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
