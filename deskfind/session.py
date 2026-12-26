# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Navadeep Pantulwar
"""Conversation memory: "it", "the second one", "only pdfs", "more"."""
from __future__ import annotations

import os
import re
import subprocess
import sys
from dataclasses import dataclass, replace
from datetime import datetime

from . import db as dbm
from .places import pretty
from .query_parser import ParsedQuery, understand
from .search import Result, Searcher, SearchOutcome, SimilarOutcome

HELP = """\
Ask in plain English, for example:
  find the last lab manual I saved in nov
  find similar copies of it          (uses the file you just found)
  similar to 3                       (similar copies of result #3)
  open it  /  open 2                 (opens with the default app)
  show it in folder                  (selects it in Explorer)
  only pdfs  /  only last week       (narrows the previous search)
  only on desktop / only in sem3 folder
  what did I add to my desktop today
  the pdf I downloaded yesterday
  lab manual in my dbms folder
  recent changes  /  history of it   (new, moved, renamed, deleted files)
  more                               (next page of results)
  latest python notebook from last week
  ml assignment between oct and nov
  stats  |  help  |  quit"""


@dataclass
class Reply:
    kind: str                           # results | similar | message | quit
    text: str = ""
    query: ParsedQuery | None = None
    outcome: SearchOutcome | None = None
    similar: SimilarOutcome | None = None
    offset: int = 0


def open_path(path: str) -> None:
    if sys.platform == "win32":
        os.startfile(path)                                  # noqa: S606 - user asked to open it
    else:
        subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", path])


def reveal_path(path: str) -> None:
    if sys.platform == "win32":
        subprocess.Popen(f'explorer /select,"{path}"')
    else:
        open_path(os.path.dirname(path))


class Session:
    def __init__(self, searcher: Searcher, use_llm: bool = False, now: datetime | None = None,
                 opener=open_path, revealer=reveal_path):
        self.searcher = searcher
        self.use_llm = use_llm
        self._now = now
        self.opener, self.revealer = opener, revealer
        self.results: list[Result] = []
        self.focus: Result | None = None
        self.last_query: ParsedQuery | None = None
        self.offset = 0

    def now(self) -> datetime:
        return self._now or datetime.now()

    # -- dispatch ------------------------------------------------------------------
    def handle(self, text: str) -> Reply:
        text = text.strip()
        if not text:
            return Reply("message")
        low = text.lower().strip(" ?!.")
        if re.fullmatch(r"(?:show\s+)?(?:recent|latest)\s+(?:changes|activity|events)|what(?:'s| is| has)?\s+(?:new|changed)"
                        r"(?:\s+(?:today|recently|lately))?|changes|activity", low):
            return Reply("message", self.recent())
        m = re.fullmatch(r"(?:show\s+)?(?:the\s+)?history(?:\s+of)?(?:\s+(it|this|that|#?\d+))?|where\s+was\s+(it|#?\d+)\s+before", low)
        if m:
            ref = (m.group(1) or m.group(2) or "it").lstrip("#")
            return Reply("message", self.history(int(ref) if ref.isdigit() else None))
        pq = understand(text, self.now(), self.use_llm)
        if pq.action == "quit":
            return Reply("quit")
        if pq.action == "help":
            return Reply("message", HELP)
        if pq.action == "stats":
            return Reply("message", self.stats())
        if pq.action == "more":
            return self._more()
        if pq.action == "refine":
            return self._refine(pq)
        if pq.action == "similar":
            return self._similar(pq)
        if pq.action in {"open", "reveal"}:
            return self._open(pq)
        return self._find(pq)

    def _find(self, pq: ParsedQuery) -> Reply:
        outcome = self.searcher.find(pq)
        if not outcome.results and pq.topic and (pq.date_from or pq.date_to):
            # Memory for dates is fuzzy: offer the best match saved at another time.
            wider = self.searcher.find(replace(pq, date_from=None, date_to=None, date_label="", limit=1))
            if wider.results and not wider.weak:
                outcome.outside = wider.results
        self.results = list(outcome.results or outcome.outside)
        self.focus = self.results[0] if self.results else None
        self.last_query, self.offset = pq, 0
        if self.searcher.n == 0:
            return Reply("message", "The index is empty. Run:  python -m deskfind index <folder>")
        return Reply("results", query=pq, outcome=outcome)

    def _more(self) -> Reply:
        if not self.last_query:
            return Reply("message", "Search for something first.")
        self.offset += self.last_query.limit
        outcome = self.searcher.find(self.last_query, offset=self.offset)
        if not outcome.results:
            self.offset -= self.last_query.limit
            return Reply("message", "No more results.")
        self.results.extend(outcome.results)
        return Reply("results", query=self.last_query, outcome=outcome, offset=self.offset)

    def _refine(self, pq: ParsedQuery) -> Reply:
        if not self.last_query:
            return self._find(replace(pq, action="find"))
        merged = replace(self.last_query, raw=f"{self.last_query.raw} + {pq.raw}")
        if pq.exts:
            merged.exts, merged.type_label = pq.exts, pq.type_label
        if pq.date_from or pq.date_to:
            merged.date_from, merged.date_to, merged.date_label = pq.date_from, pq.date_to, pq.date_label
        if pq.sort != "relevance":
            merged.sort = pq.sort
        if pq.known_folder or pq.folder_phrase:
            merged.known_folder, merged.folder_phrase = pq.known_folder, pq.folder_phrase
            merged.folder_ids, merged.folder_label = None, ""
        if pq.time_field == "arrived":
            merged.time_field = "arrived"
        merged.notes = []
        return self._find(merged)

    def _pick(self, pq: ParsedQuery) -> tuple[Result | None, str]:
        """Resolve 'it' / '#2' / a described file to one Result."""
        if pq.topic or (pq.has_filters and pq.target is None):
            found = self._find(replace(pq, action="find", limit=max(pq.limit, 5), target=None))
            if not self.results:
                return None, found.text or f"No file matches '{pq.topic}'."
            index = (pq.target or 1) - 1
            return (self.results[index] if index < len(self.results) else self.results[0]), ""
        if pq.target is not None:
            if 1 <= pq.target <= len(self.results):
                return self.results[pq.target - 1], ""
            return None, f"There is no result #{pq.target} (I have {len(self.results)})."
        if self.focus is None:
            return None, "Find a file first, then ask about it (e.g. 'find my dbms lab manual')."
        return self.focus, ""

    def _similar(self, pq: ParsedQuery) -> Reply:
        target, error = self._pick(pq)
        if target is None:
            return Reply("message", error)
        outcome = self.searcher.find_similar(target.id)
        self.focus = target
        self.results = outcome.flat()
        return Reply("similar", similar=outcome, query=pq)

    def _open(self, pq: ParsedQuery) -> Reply:
        target, error = self._pick(pq)
        if target is None:
            return Reply("message", error)
        if not os.path.exists(target.path):
            return Reply("message", f"File no longer exists: {target.path} (re-run index).")
        self.focus = target
        try:
            (self.revealer if pq.action == "reveal" else self.opener)(target.path)
        except OSError as err:
            return Reply("message", f"Could not open {target.path}: {err}")
        verb = "Showing in Explorer" if pq.action == "reveal" else "Opened"
        return Reply("message", f"{verb}: {target.path}")

    def recent(self, limit: int = 25) -> str:
        rows = self.searcher.db.execute(
            "SELECT time, action, path, old_path FROM events ORDER BY time DESC, id DESC LIMIT ?", (limit,)).fetchall()
        if not rows:
            return ("No changes recorded yet. Changes are tracked from the second scan on: run "
                    "'deskfind index' again later, or keep 'deskfind watch' running.")
        lines = ["Recent changes:"]
        for t, action, path, old in rows:
            line = f"  {datetime.fromtimestamp(t):%d %b %H:%M}  {action:<8} {pretty(path)}"
            if old and action in {"moved", "renamed"}:
                line += f"\n{'':26}was {pretty(old)}"
            lines.append(line)
        return "\n".join(lines)

    def history(self, target: int | None = None) -> str:
        if target is not None:
            if not 1 <= target <= len(self.results):
                return f"There is no result #{target}."
            res = self.results[target - 1]
        elif self.focus is None:
            return "Find a file first, then ask for its history."
        else:
            res = self.focus
        rows = self.searcher.db.execute(
            "SELECT time, action, path, old_path FROM events WHERE file_id = ? ORDER BY time", (res.id,)).fetchall()
        lines = [f"History of {res.name}:",
                 f"  {datetime.fromtimestamp(res.created):%d %b %Y %H:%M}  created (per Windows)"]
        for t, action, path, old in rows:
            detail = f"{pretty(old)}  ->  {pretty(path)}" if old else pretty(path)
            lines.append(f"  {datetime.fromtimestamp(t):%d %b %Y %H:%M}  {action:<8} {detail}")
        lines.append(f"  now at {pretty(res.path)}")
        return "\n".join(lines)

    def stats(self) -> str:
        db = self.searcher.db
        total = db.execute("SELECT COUNT(*) FROM files").fetchone()[0]
        by_status = db.execute("SELECT status, COUNT(*) FROM files GROUP BY status ORDER BY 2 DESC").fetchall()
        by_ext = db.execute("SELECT ext, COUNT(*) FROM files GROUP BY ext ORDER BY 2 DESC LIMIT 8").fetchall()
        roots = [r[0] for r in db.execute("SELECT path FROM roots ORDER BY path")]
        model = db.execute("SELECT value FROM meta WHERE key = 'embed_model'").fetchone()
        tiers = dict(db.execute("SELECT tier, COUNT(*) FROM files GROUP BY tier").fetchall())
        folders = db.execute("SELECT COUNT(*) FROM folders").fetchone()[0]
        excluded = dbm.excludes(db)
        lines = [f"Files indexed: {total:,}  (content read: {tiers.get('content', 0):,}, "
                 f"name/date only: {tiers.get('name', 0):,})  in {folders:,} folders",
                 "By status:  " + ", ".join(f"{s} {c:,}" for s, c in by_status),
                 "Top types:  " + ", ".join(f"{e or '(none)'} {c:,}" for e, c in by_ext),
                 f"Embedding model: {model[0] if model else '-'}",
                 "Roots:", *[f"  {r}" for r in roots]]
        if excluded:
            lines += ["Excluded:", *[f"  {e}" for e in excluded]]
        return "\n".join(lines)
