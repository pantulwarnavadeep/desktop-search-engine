# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Navadeep Pantulwar
"""Ranking ("find the last lab manual in Nov"), folder scoping and similar-copy detection.

Every query is filtered first (dates, types, folder subtree), then a bounded pool of
candidates is scored in full: the best matches by meaning, by name (trigram index) and
by keyword (BM25). That keeps queries fast on a whole PC, not only on one folder.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
from rapidfuzz import fuzz

from . import config, db as dbm
from .db import norm
from .embedder import get_embedder
from .features import copy_stem, file_sha256, humanize, name_text, words
from .places import known_folders, pretty
from .query_parser import ParsedQuery

# Column positions in Searcher.rows (blobs are kept out of rows to save memory).
ID, PATH, NAME, EXT, SIZE, MODIFIED, CREATED, STATUS, BYTE_HASH, TEXT_HASH, PREVIEW, FOLDER, TIER, ARRIVED = range(14)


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
    arrived: float | None = None
    tier: str = "content"
    score: float = 0.0
    meaning: float = 0.0
    name_score: float = 0.0
    keyword: float = 0.0
    snippet: str = ""
    similarity: float | None = None   # filled in by find_similar
    group: str = ""
    copies: list[str] = field(default_factory=list)   # exact duplicates folded into this result
    more_in_folder: int = 0           # listings: further files from the same folder not shown


@dataclass
class SearchOutcome:
    results: list[Result]
    weak: bool = False                # nothing scored above MIN_SCORE
    candidates: int = 0               # files left after filters (after folding)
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


class _Compact:
    """Vectors for the rows that have them, plus a row -> vector-row map."""

    def __init__(self, n: int, blobs: list[tuple[int, bytes]], dtype, width: int):
        good = [(p, b) for p, b in blobs if b is not None and len(b) == width * np.dtype(dtype).itemsize]
        self.rows = np.array([p for p, _ in good], dtype=np.int64)
        self.mat = (np.frombuffer(b"".join(b for _, b in good), dtype=dtype).reshape(len(good), width)
                    if good else np.zeros((0, width), dtype=dtype))
        self.index = np.full(n, -1, dtype=np.int64)
        self.index[self.rows] = np.arange(len(good))

    def has(self, p: int) -> bool:
        return self.index[p] >= 0

    def vec(self, p: int):
        return self.mat[self.index[p]]

    def scores(self, n: int, qv) -> np.ndarray:
        """Similarity of every row to qv (0 where a row has no vector)."""
        out = np.zeros(n, dtype=np.float32)
        if len(self.rows):
            out[self.rows] = self.mat @ qv
        return out


class Searcher:
    """Holds metadata and vectors in memory and reloads them when the index changes."""

    def __init__(self, db, embedder=None):
        self.db = db
        self.embedder = embedder or get_embedder()
        self._version = None
        self.refresh()

    # -- loading ---------------------------------------------------------------------
    def refresh(self, force: bool = False) -> None:
        version = dbm.get_meta(self.db, "index_version", "0")
        if not force and version == self._version:
            return
        self._version = version
        rows, cards, contents, minhashes = [], [], [], []
        cur = self.db.execute(
            "SELECT id, path, name, ext, size, modified, created, status, byte_hash, text_hash, "
            "preview, folder_id, tier, arrived, card_emb, content_emb, minhash FROM files ORDER BY id")
        for p, r in enumerate(cur):
            rows.append(r[:14])
            cards.append((p, r[14]))
            contents.append((p, r[15]))
            minhashes.append((p, r[16]))
        self.rows = rows
        self.n = n = len(rows)
        self.ids = np.array([r[ID] for r in rows], dtype=np.int64)
        self.pos = {int(i): p for p, i in enumerate(self.ids)}
        self.modified = np.array([r[MODIFIED] or 0 for r in rows], dtype=np.float64)
        self.created = np.array([r[CREATED] or 0 for r in rows], dtype=np.float64)
        # "Added" time: when deskfind saw it arrive; for files that were already there,
        # Windows' creation time (set by downloads and copies) is the best estimate.
        self.arrived = np.array([r[ARRIVED] or r[CREATED] or 0 for r in rows], dtype=np.float64)
        self.exts = np.array([r[EXT] for r in rows], dtype=object)
        self.folder = np.array([r[FOLDER] or -1 for r in rows], dtype=np.int64)
        # Files inside installed apps and dataset dumps are rarely what someone means.
        self.prior = np.array([config.MACHINE_FILE_WEIGHT if r[STATUS] in ("program", "bulk") else 1.0
                               for r in rows], dtype=np.float32)
        dim = next((len(b) // 4 for _, b in cards if b is not None), 384)
        self.card = _Compact(n, cards, np.float32, dim)
        self.content = _Compact(n, contents, np.float32, dim)
        self.minhash = _Compact(n, minhashes, np.uint64, config.NUM_PERM)
        self._copy_stems = None

        chunk_rows = self.db.execute("SELECT file_id, idx, emb FROM chunks ORDER BY file_id, idx").fetchall()
        keep = [c for c in chunk_rows if int(c[0]) in self.pos and c[2] is not None and len(c[2]) == dim * 4]
        self.chunk_file = np.array([self.pos[int(c[0])] for c in keep], dtype=np.int64)
        self.chunk_idx = np.array([c[1] for c in keep], dtype=np.int64)
        self.chunk_mat = (np.frombuffer(b"".join(c[2] for c in keep), dtype=np.float32).reshape(len(keep), dim)
                          if keep else np.zeros((0, dim), dtype=np.float32))
        if len(self.chunk_file):
            change = np.flatnonzero(np.diff(self.chunk_file)) + 1
            self.seg_starts = np.concatenate([[0], change])
            self.seg_files = self.chunk_file[self.seg_starts]
            self.seg_ends = np.concatenate([self.seg_starts[1:], [len(self.chunk_file)]])
        else:
            self.seg_starts = self.seg_files = self.seg_ends = np.zeros(0, dtype=np.int64)
        self.seg_of_file = {int(f): (int(s), int(e)) for f, s, e in zip(self.seg_files, self.seg_starts, self.seg_ends)}

        self.folders = {fid: (path, parent, name) for fid, path, parent, name in
                        self.db.execute("SELECT id, path, parent_id, name FROM folders")}
        self.folder_by_path = {norm(v[0]): k for k, v in self.folders.items()}
        self.children: dict[int, list[int]] = {}
        for fid, (_p, parent, _n) in self.folders.items():
            if parent is not None:
                self.children.setdefault(parent, []).append(fid)

    def result(self, p: int) -> Result:
        r = self.rows[p]
        return Result(id=r[ID], path=r[PATH], name=r[NAME], ext=r[EXT], size=r[SIZE] or 0,
                      modified=r[MODIFIED] or 0, created=r[CREATED] or 0, status=r[STATUS] or "",
                      arrived=float(self.arrived[p]) or None, tier=r[TIER] or "content",
                      snippet=r[PREVIEW] or "")

    @property
    def copy_stems(self) -> list[str]:
        if self._copy_stems is None:
            self._copy_stems = [copy_stem(Path(r[PATH]).stem) for r in self.rows]
        return self._copy_stems

    # -- places -------------------------------------------------------------------------
    def _subtree(self, ids) -> set[int]:
        out, stack = set(), list(ids)
        while stack:
            f = stack.pop()
            if f in out:
                continue
            out.add(f)
            stack.extend(self.children.get(f, ()))
        return out

    def folder_id(self, path: str) -> int | None:
        return self.folder_by_path.get(norm(str(Path(path))))

    def result_for_path(self, path: str) -> Result | None:
        self.refresh()
        file_id = self.id_for_path(path)
        return self.result(self.pos[file_id]) if file_id is not None and file_id in self.pos else None

    def resolve_places(self, pq: ParsedQuery) -> None:
        """Folder words ('on desktop', 'in my dbms folder', 'on A: drive') and a chosen folder -> folder ids."""
        if pq.folder_ids is not None:
            return
        self._resolve_words(pq)
        if pq.scope_folder:
            fid = self.folder_id(pq.scope_folder)
            scope = self._subtree([fid]) if fid is not None else set()
            if fid is None:
                pq.notes.append(f"{pretty(pq.scope_folder)} is not indexed yet")
            pq.folder_ids = scope if pq.folder_ids is None else pq.folder_ids & scope
            pq.folder_label = (f"{pq.folder_label}, " if pq.folder_label else "") + pretty(pq.scope_folder)

    def _resolve_words(self, pq: ParsedQuery) -> None:
        if not (pq.known_folder or pq.folder_phrase):
            return
        if pq.known_folder:
            path = known_folders().get(pq.known_folder)
            fid = self.folder_by_path.get(norm(path)) if path else None
            if fid is None:
                pq.notes.append(f"{pq.known_folder.capitalize()} is not indexed yet"
                                + (f" ({path})" if path else ""))
                pq.folder_ids, pq.folder_label = set(), pq.known_folder.capitalize()
                return
            pq.folder_ids, pq.folder_label = self._subtree([fid]), pretty(path)
            return

        phrase = pq.folder_phrase
        if re.fullmatch(r"[A-Za-z]:", phrase):                          # a drive
            fid = self.folder_by_path.get(norm(phrase))
            if fid is None:
                pq.notes.append(f"Drive {phrase} is not indexed")
                pq.folder_ids = set()
            else:
                pq.folder_ids = self._subtree([fid])
            pq.folder_label = f"{phrase.upper()} drive"
            return

        target = humanize(phrase).lower()
        scored = []
        for fid, (path, parent, name) in self.folders.items():
            n = humanize(name).lower()
            parent_name = humanize(self.folders[parent][2]).lower() if parent in self.folders else ""
            s = max(fuzz.ratio(target, n), fuzz.token_sort_ratio(target, n),
                    fuzz.ratio(target, f"{parent_name} {n}".strip()))
            if target.replace(" ", "") == n.replace(" ", ""):
                s = 100
            if s >= 85:
                scored.append((s, -len(path), fid))
        if not scored:
            pq.notes.append(f"No folder named '{phrase}'; searched everywhere")
            pq.topic = f"{pq.topic} {phrase}".strip()
            return
        scored.sort(reverse=True)
        best = scored[0][0]
        picked = [fid for s, _, fid in scored if s >= best - 2]
        pq.folder_ids = self._subtree(picked)
        label = pretty(self.folders[picked[0]][0])
        pq.folder_label = label + (f" (+{len(picked) - 1} more folders)" if len(picked) > 1 else "")

    # -- find ----------------------------------------------------------------------------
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

    def _name_hits(self, topic: str) -> set[int]:
        """Substring matches on file and folder names via the trigram index."""
        terms = [t for t in dict.fromkeys(words(topic)) if len(t) >= 3][:8]
        if not terms:
            return set()
        match = " OR ".join('"' + t.replace('"', '""') + '"' for t in terms)
        try:
            rows = self.db.execute("SELECT rowid FROM names WHERE names MATCH ? LIMIT 5000", (match,))
            return {self.pos[int(r[0])] for r in rows if int(r[0]) in self.pos}
        except Exception:
            return set()

    def _snippet(self, p: int, qv: np.ndarray | None, topic: str) -> str:
        seg = self.seg_of_file.get(p)
        if seg is None:
            return self.rows[p][PREVIEW] or ""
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
        self.resolve_places(pq)
        when = self.arrived if pq.time_field == "arrived" else self.modified
        mask = np.ones(self.n, dtype=bool)
        if pq.date_from:
            mask &= when >= pq.date_from
        if pq.date_to:
            mask &= when < pq.date_to
        if pq.exts:
            mask &= np.isin(self.exts, list(pq.exts))
        if pq.folder_ids is not None:
            mask &= np.isin(self.folder, list(pq.folder_ids))
        cand = np.flatnonzero(mask)
        outcome = SearchOutcome([], candidates=len(cand), total=self.n)
        if len(cand) == 0:
            return outcome

        qv = None
        if pq.topic:
            qv = self.embedder.encode([pq.topic])[0]
            meaning_all = self.card.scores(self.n, qv)
            if len(self.chunk_file):
                sims = self.chunk_mat @ qv
                chunk_best = np.zeros(self.n, dtype=np.float32)
                chunk_best[self.seg_files] = np.maximum.reduceat(sims, self.seg_starts)
                meaning_all = np.maximum(meaning_all, chunk_best)
            meaning_all = np.clip(meaning_all, 0, 1)
            kw_map = self._keyword_scores(pq.topic)

            if len(cand) > config.RERANK_POOL:              # bound the expensive scoring
                top = cand[np.argpartition(-meaning_all[cand], config.RERANK_POOL)[: config.RERANK_POOL]]
                extra = (self._name_hits(pq.topic) | {self.pos[i] for i in kw_map if i in self.pos})
                pool = np.union1d(top, np.array(sorted(extra), dtype=np.int64))
                cand = pool[mask[pool]]
            meaning = meaning_all[cand]
            names = np.array([fuzz.token_set_ratio(pq.topic, name_text(Path(self.rows[p][PATH]))) / 100
                              for p in cand])
            kw = np.array([kw_map.get(int(self.ids[p]), 0.0) for p in cand])
            score = (config.W_MEANING * meaning + config.W_NAME * names + config.W_KEYWORD * kw) * self.prior[cand]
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

        # Sort: newest/oldest by time (ties -> the original, created first), else by score.
        t = when[cand]
        if pq.sort == "newest" or (not pq.topic and pq.sort == "relevance"):
            order = sorted(keep, key=lambda i: (-t[i], self.created[cand[i]], -score[i]))
        elif pq.sort == "oldest":
            order = sorted(keep, key=lambda i: (t[i], self.created[cand[i]], -score[i]))
        else:
            order = sorted(keep, key=lambda i: -score[i])

        # Fold exact duplicates (same bytes) into one entry, represented by the original.
        groups: dict[str, list[int]] = {}
        slots: list = []
        for i in order:
            h = self.rows[int(cand[i])][BYTE_HASH]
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
            copies[rep] = [self.rows[int(cand[i])][PATH] for i in members if i != rep]

        # Listings without a topic ("what did I add today"): a dataset unzipped today
        # should not hide everything else, so show a few files per folder.
        more: dict[int, int] = {}
        if not pq.topic:
            per_folder: dict[int, list[int]] = {}
            folded = []
            for i in shown:
                f = int(self.folder[cand[i]])
                bucket = per_folder.setdefault(f, [])
                if len(bucket) < config.FOLD_PER_FOLDER:
                    bucket.append(i)
                    folded.append(i)
                else:
                    more[bucket[-1]] = more.get(bucket[-1], 0) + 1
            shown = folded

        for i in shown[offset : offset + pq.limit]:
            p = int(cand[i])
            res = self.result(p)
            res.copies = copies.get(i, [])
            res.more_in_folder = more.get(i, 0)
            res.score, res.meaning = float(score[i]), float(meaning[i])
            res.name_score, res.keyword = float(names[i]), float(kw[i])
            res.snippet = self._snippet(p, qv, pq.topic)
            outcome.results.append(res)
        outcome.candidates = len(shown)
        return outcome

    # -- similar copies --------------------------------------------------------------------
    def _exact_by_size(self, t: int) -> list[int]:
        """For files whose bytes were never hashed (photos, zips...): hash same-size files now."""
        r = self.rows[t]
        if not r[SIZE] or r[STATUS] == "cloud" or not Path(r[PATH]).exists():
            return []
        same = self.db.execute("SELECT id, path, byte_hash, status FROM files WHERE size = ? AND id != ? LIMIT 200",
                               (r[SIZE], r[ID])).fetchall()
        if not same:
            return []
        try:
            mine = r[BYTE_HASH] or file_sha256(Path(r[PATH]))
        except OSError:
            return []
        hits = []
        for fid, path, h, status in same:
            if status == "cloud":
                continue
            if h is None:
                try:
                    h = file_sha256(Path(path))
                    self.db.execute("UPDATE files SET byte_hash = ? WHERE id = ? AND byte_hash IS NULL", (h, fid))
                except OSError:
                    continue
            if h == mine and fid in self.pos:
                hits.append(self.pos[fid])
        self.db.commit()
        return hits

    def find_similar(self, file_id: int) -> SimilarOutcome:
        self.refresh()
        t = self.pos[int(file_id)]
        target = self.result(t)
        row = self.rows[t]
        byte_hash, text_hash = row[BYTE_HASH], row[TEXT_HASH]
        out = SimilarOutcome(target, {g: [] for g in GROUP_ORDER})

        jac = np.zeros(self.n)
        if self.minhash.has(t) and len(self.minhash.rows):
            jac[self.minhash.rows] = (self.minhash.mat == self.minhash.vec(t)).mean(axis=1)
        if self.content.has(t):
            cos = self.card.scores(self.n, self.card.vec(t)) if self.card.has(t) else np.zeros(self.n)
            if len(self.content.rows):
                cos[self.content.rows] = self.content.mat @ self.content.vec(t)
        elif self.card.has(t):
            cos = self.card.scores(self.n, self.card.vec(t))
        else:
            cos = np.zeros(self.n, dtype=np.float32)

        exact = set(self._exact_by_size(t)) if not byte_hash else set()
        stems, my_stem = self.copy_stems, self.copy_stems[t]
        # Only rows that can land in some group are visited (vectorised pre-filter).
        hit = (jac >= config.EDITED_JACCARD) | (cos >= config.RELATED_COSINE)
        if byte_hash:
            hit |= np.array([r[BYTE_HASH] == byte_hash for r in self.rows])
        if text_hash:
            hit |= np.array([r[TEXT_HASH] == text_hash for r in self.rows])
        if my_stem:
            hit |= np.array([s == my_stem for s in stems])
        hit[list(exact)] = True
        hit[t] = False
        related = []
        for p in np.flatnonzero(hit):
            p = int(p)
            r = self.rows[p]
            res = None
            if p in exact or (byte_hash and r[BYTE_HASH] == byte_hash):
                res, group, sim = self.result(p), "Exact copies", 1.0
            elif (text_hash and r[TEXT_HASH] == text_hash) or jac[p] >= config.SAME_CONTENT_JACCARD:
                same_text = bool(text_hash and r[TEXT_HASH] == text_hash)
                res, group, sim = self.result(p), "Same content (other format or name)", max(float(jac[p]), 0.99 if same_text else 0)
            elif jac[p] >= config.EDITED_JACCARD:
                res, group, sim = self.result(p), "Edited versions", float(jac[p])
            elif my_stem and stems[p] == my_stem:
                res, group, sim = self.result(p), "Same file name elsewhere", float(max(cos[p], 0))
            elif cos[p] >= config.RELATED_COSINE:
                related.append((float(cos[p]), p))
                continue
            if res is not None:
                res.similarity, res.group = sim, group
                out.groups[group].append(res)

        for sim, p in sorted(related, reverse=True)[: config.MAX_RELATED]:
            res = self.result(p)
            # Without text on both sides the score only compares names, so say so.
            by_name = not (self.content.has(t) and self.content.has(p))
            res.group = "Related by name (content not readable)" if by_name else "Related (same topic)"
            res.similarity = sim
            out.groups[res.group].append(res)
        for g, items in out.groups.items():
            if g != "Exact copies":
                items.sort(key=lambda r: -(r.similarity or 0))
            else:
                items.sort(key=lambda r: r.modified)
        out.groups = {g: v for g, v in out.groups.items() if v}
        if not out.groups and cos.any():                  # nothing close: still show the nearest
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
