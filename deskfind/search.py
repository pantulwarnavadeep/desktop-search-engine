# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Navadeep Pantulwar
"""Ranking ("find the last lab manual in Nov") and similar-copy detection."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
from rapidfuzz import fuzz

from . import config, db as dbm
from .embedder import get_embedder
from .features import copy_stem, name_text, words
from .query_parser import ParsedQuery


@dataclass
class Result:
    id: int
    path: str
    name: str
    ext: str
    size: int
    modified: float
    created: float
    status: str
    score: float = 0.0
    meaning: float = 0.0
    name_score: float = 0.0
    keyword: float = 0.0
    snippet: str = ""
    similarity: float | None = None   # filled in by find_similar
    group: str = ""
    copies: list[str] = field(default_factory=list)   # exact duplicates folded into this result


@dataclass
class SearchOutcome:
    results: list[Result]
    weak: bool = False                # nothing scored above MIN_SCORE
    candidates: int = 0               # files left after date/type filters
    total: int = 0
    outside: list[Result] = field(default_factory=list)   # best match ignoring the dates


@dataclass
class SimilarOutcome:
    target: Result
    groups: dict[str, list[Result]] = field(default_factory=dict)

    def flat(self) -> list[Result]:
        return [r for g in self.groups.values() for r in g]


GROUP_ORDER = [
    "Exact copies",
    "Same content (other format or name)",
    "Edited versions",
    "Same file name elsewhere",
    "Related (same topic)",
    "Related by name (content not readable)",
]


def _blob_matrix(blobs, dtype, width):
    out = np.zeros((len(blobs), width), dtype=dtype)
    mask = np.zeros(len(blobs), dtype=bool)
    for i, b in enumerate(blobs):
        if b is not None:
            v = np.frombuffer(b, dtype=dtype)
            if v.shape[0] == width:
                out[i], mask[i] = v, True
    return out, mask


class Searcher:
    """Holds the index in memory (vectors + metadata) and reloads it when it changes."""

    def __init__(self, db, embedder=None):
        self.db = db
        self.embedder = embedder or get_embedder()
        self._version = None
        self.refresh()

    # -- loading ---------------------------------------------------------------
    def refresh(self, force: bool = False) -> None:
        version = dbm.get_meta(self.db, "index_version", "0")
        if not force and version == self._version:
            return
        self._version = version
        rows = self.db.execute(
            "SELECT id, path, name, ext, size, modified, created, status, byte_hash, "
            "text_hash, minhash, card_emb, content_emb, preview FROM files ORDER BY id"
        ).fetchall()
        self.rows = rows
        self.n = len(rows)
        self.ids = np.array([r[0] for r in rows], dtype=np.int64)
        self.pos = {int(i): p for p, i in enumerate(self.ids)}
        self.modified = np.array([r[5] or 0 for r in rows], dtype=np.float64)
        self.created = np.array([r[6] or 0 for r in rows], dtype=np.float64)
        self.exts = np.array([r[3] for r in rows], dtype=object)
        self.names = [name_text(Path(r[1])) for r in rows]
        self.copy_stems = [copy_stem(Path(r[1]).stem) for r in rows]

        dim = self._dim(rows)
        self.card, self.card_ok = _blob_matrix([r[11] for r in rows], np.float32, dim)
        self.content, self.content_ok = _blob_matrix([r[12] for r in rows], np.float32, dim)
        self.minhash, self.minhash_ok = _blob_matrix([r[10] for r in rows], np.uint64, config.NUM_PERM)

        chunk_rows = self.db.execute("SELECT file_id, idx, emb FROM chunks ORDER BY file_id, idx").fetchall()
        keep = [c for c in chunk_rows if int(c[0]) in self.pos]
        self.chunk_file = np.array([self.pos[int(c[0])] for c in keep], dtype=np.int64)
        self.chunk_idx = np.array([c[1] for c in keep], dtype=np.int64)
        self.chunk_mat, ok = _blob_matrix([c[2] for c in keep], np.float32, dim)
        self.chunk_mat[~ok] = 0
        if len(self.chunk_file):
            change = np.flatnonzero(np.diff(self.chunk_file)) + 1
            self.seg_starts = np.concatenate([[0], change])
            self.seg_files = self.chunk_file[self.seg_starts]
            self.seg_ends = np.concatenate([self.seg_starts[1:], [len(self.chunk_file)]])
        else:
            self.seg_starts = self.seg_files = self.seg_ends = np.zeros(0, dtype=np.int64)
        self.seg_of_file = {int(f): (int(s), int(e)) for f, s, e in zip(self.seg_files, self.seg_starts, self.seg_ends)}

    @staticmethod
    def _dim(rows) -> int:
        for r in rows:
            if r[11] is not None:
                return len(r[11]) // 4
        return 384

    def result(self, p: int) -> Result:
        r = self.rows[p]
        return Result(id=r[0], path=r[1], name=r[2], ext=r[3], size=r[4] or 0,
                      modified=r[5] or 0, created=r[6] or 0, status=r[7] or "", snippet=r[13] or "")

    # -- find --------------------------------------------------------------------
    def _keyword_scores(self, topic: str) -> dict[int, float]:
        terms = list(dict.fromkeys(words(topic)))[:12]
        if not terms:
            return {}
        match = " OR ".join('"' + t.replace('"', '""') + '"' for t in terms)
        try:
            rows = self.db.execute(
                "SELECT rowid, bm25(fts, 3.0, 1.0) FROM fts WHERE fts MATCH ? ORDER BY 2 LIMIT 5000",
                (match,),
            ).fetchall()
        except Exception:
            return {}
        if not rows:
            return {}
        best = max(-b for _, b in rows) or 1.0
        return {int(rid): max(0.0, -b) / best for rid, b in rows}

    def _snippet(self, p: int, qv: np.ndarray | None, topic: str) -> str:
        seg = self.seg_of_file.get(p)
        if seg is None:
            return self.rows[p][13] or ""
        s, e = seg
        k = s if qv is None else s + int(np.argmax(self.chunk_mat[s:e] @ qv))
        row = self.db.execute("SELECT text FROM chunks WHERE file_id = ? AND idx = ?",
                              (int(self.ids[p]), int(self.chunk_idx[k]))).fetchone()
        text = " ".join((row[0] if row else "").split())
        for t in words(topic):
            m = re.search(re.escape(t), text, re.I)
            if m:
                start = max(0, m.start() - 80)
                return ("..." if start else "") + text[start : start + 260]
        return text[:260]

    def find(self, pq: ParsedQuery, offset: int = 0) -> SearchOutcome:
        self.refresh()
        if self.n == 0:
            return SearchOutcome([], total=0)
        mask = np.ones(self.n, dtype=bool)
        if pq.date_from:
            mask &= self.modified >= pq.date_from
        if pq.date_to:
            mask &= self.modified < pq.date_to
        if pq.exts:
            mask &= np.isin(self.exts, list(pq.exts))
        cand = np.flatnonzero(mask)
        outcome = SearchOutcome([], candidates=len(cand), total=self.n)
        if len(cand) == 0:
            return outcome

        qv = None
        if pq.topic:
            qv = self.embedder.encode([pq.topic])[0]
            card_sim = np.where(self.card_ok, self.card @ qv, 0.0)
            chunk_best = np.zeros(self.n, dtype=np.float32)
            if len(self.chunk_file):
                sims = self.chunk_mat @ qv
                chunk_best[self.seg_files] = np.maximum.reduceat(sims, self.seg_starts)
            meaning = np.clip(np.maximum(card_sim, chunk_best), 0, 1)[cand]
            names = np.array([fuzz.token_set_ratio(pq.topic, self.names[p]) / 100 for p in cand])
            kw_map = self._keyword_scores(pq.topic)
            kw = np.array([kw_map.get(int(self.ids[p]), 0.0) for p in cand])
            score = config.W_MEANING * meaning + config.W_NAME * names + config.W_KEYWORD * kw
            best = float(score.max())
            outcome.weak = best < config.MIN_SCORE
            if outcome.weak:
                keep = np.argsort(-score)[:3]                 # show the closest anyway
            else:
                gate = config.RELATIVE_GATE * best if pq.sort != "relevance" else config.MIN_SCORE
                keep = np.flatnonzero(score >= max(config.MIN_SCORE, gate))
        else:
            meaning = names = kw = np.zeros(len(cand))
            score = np.ones(len(cand))
            keep = np.arange(len(cand))

        # Sort: newest/oldest by saved time (ties -> the original, created first),
        # otherwise by score.
        if pq.sort == "newest" or (not pq.topic and pq.sort == "relevance"):
            order = sorted(keep, key=lambda i: (-self.modified[cand[i]], self.created[cand[i]], -score[i]))
        elif pq.sort == "oldest":
            order = sorted(keep, key=lambda i: (self.modified[cand[i]], self.created[cand[i]], -score[i]))
        else:
            order = sorted(keep, key=lambda i: -score[i])

        # Fold exact duplicates (same bytes) into one entry, placed where the group
        # first appears and represented by the original (the copy created first).
        groups: dict[str, list[int]] = {}
        slots: list = []
        for i in order:
            h = self.rows[int(cand[i])][8]
            if not h:
                slots.append([i])
            elif h in groups:
                groups[h].append(i)
            else:
                groups[h] = [i]
                slots.append(groups[h])
        shown: list[int] = []
        copies: dict[int, list[str]] = {}
        for members in slots:
            rep = min(members, key=lambda i: self.created[cand[i]])
            shown.append(rep)
            copies[rep] = [self.rows[int(cand[i])][1] for i in members if i != rep]

        for i in shown[offset : offset + pq.limit]:
            p = int(cand[i])
            res = self.result(p)
            res.copies = copies.get(i, [])
            res.score, res.meaning = float(score[i]), float(meaning[i])
            res.name_score, res.keyword = float(names[i]), float(kw[i])
            res.snippet = self._snippet(p, qv, pq.topic)
            outcome.results.append(res)
        outcome.candidates = len(shown)
        return outcome

    # -- similar copies ----------------------------------------------------------
    def find_similar(self, file_id: int) -> SimilarOutcome:
        self.refresh()
        t = self.pos[int(file_id)]
        target = self.result(t)
        row = self.rows[t]
        byte_hash, text_hash = row[8], row[9]
        out = SimilarOutcome(target, {g: [] for g in GROUP_ORDER})

        jac = np.zeros(self.n)
        if self.minhash_ok[t]:
            jac = (self.minhash == self.minhash[t]).mean(axis=1)
            jac[~self.minhash_ok] = 0
        if self.content_ok[t]:
            cos = self.content @ self.content[t]
            cos[~self.content_ok] = (self.card @ self.card[t])[~self.content_ok]
        else:
            cos = self.card @ self.card[t]

        related = []
        for p in range(self.n):
            if p == t:
                continue
            r = self.rows[p]
            res = None
            if byte_hash and r[8] == byte_hash:
                res, group, sim = self.result(p), "Exact copies", 1.0
            elif (text_hash and r[9] == text_hash) or jac[p] >= config.SAME_CONTENT_JACCARD:
                res, group, sim = self.result(p), "Same content (other format or name)", max(float(jac[p]), 0.99 if text_hash and r[9] == text_hash else 0)
            elif jac[p] >= config.EDITED_JACCARD:
                res, group, sim = self.result(p), "Edited versions", float(jac[p])
            elif self.copy_stems[p] and self.copy_stems[p] == self.copy_stems[t]:
                res, group, sim = self.result(p), "Same file name elsewhere", float(max(cos[p], 0))
            elif cos[p] >= config.RELATED_COSINE:
                related.append((float(cos[p]), p))
                continue
            if res is not None:
                res.similarity, res.group = sim, group
                out.groups[group].append(res)

        for sim, p in sorted(related, reverse=True)[: config.MAX_RELATED]:
            res = self.result(p)
            # Without text on either side the score only compares names, so say so.
            by_name = not (self.content_ok[t] and self.content_ok[p])
            res.group = "Related by name (content not readable)" if by_name else "Related (same topic)"
            res.similarity = sim
            out.groups[res.group].append(res)
        for g, items in out.groups.items():
            if g != "Exact copies":
                items.sort(key=lambda r: -(r.similarity or 0))
            else:
                items.sort(key=lambda r: r.modified)
        out.groups = {g: v for g, v in out.groups.items() if v}
        if not out.groups:                             # nothing close: still show the nearest files
            nearest = [p for p in np.argsort(-cos) if p != t][:3]
            out.groups["Closest files (not copies)"] = []
            for p in nearest:
                res = self.result(int(p))
                res.similarity, res.group = float(max(cos[p], 0)), "Closest files (not copies)"
                out.groups["Closest files (not copies)"].append(res)
        return out

    def id_for_path(self, path: str) -> int | None:
        row = self.db.execute("SELECT id FROM files WHERE lower(path) = lower(?)", (str(Path(path).resolve()),)).fetchone()
        return int(row[0]) if row else None
