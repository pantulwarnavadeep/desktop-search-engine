# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Navadeep Pantulwar
"""Live updates: notice new, moved and deleted files within seconds.

Windows reports changes per folder (ReadDirectoryChangesW, via watchdog). Those reports
can be dropped when many arrive at once, so the watcher never trusts them for details:
it only collects *which folders changed*, waits until they are quiet, then rescans just
those folders (move detection, events and indexing all come from the normal scanner).
A full reconcile scan runs periodically and catches anything that was missed.
"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

from . import config, db as dbm
from .db import norm
from .indexer import IndexStats, index_roots


class _Collector:
    def __init__(self, ignore):
        self.dirty: dict[str, float] = {}
        self.lock = threading.Lock()
        self.ignore = ignore

    def mark(self, path: str, is_dir: bool) -> None:
        folder = path if is_dir else os.path.dirname(path)
        if self.ignore(folder):
            return
        with self.lock:
            self.dirty[folder] = time.time()
            if is_dir:                                   # a folder appeared/vanished: its parent changed
                self.dirty[os.path.dirname(folder.rstrip("\\/"))] = time.time()

    def take_quiet(self, quiet: float) -> list[str]:
        now = time.time()
        with self.lock:
            ready = [d for d, t in self.dirty.items() if now - t >= quiet]
            for d in ready:
                del self.dirty[d]
        ready.sort(key=len)                              # keep only top-most folders
        out: list[str] = []
        for d in ready:
            nd = norm(d)
            if not any(nd == norm(o) or nd.startswith(norm(o) + "\\") for o in out):
                out.append(d)
        return out


class Watcher:
    def __init__(self, db_path: Path, quiet_seconds: float = 2.0, reconcile_minutes: float = 15.0,
                 report=None):
        self.db_path = Path(db_path)
        self.quiet = quiet_seconds
        self.reconcile_every = reconcile_minutes * 60
        self.report = report or (lambda stats: None)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.observer = None

    # Which paths are worth a rescan: same rules as the scanner, plus our own files.
    def _ignored(self, folder: str) -> bool:
        low = norm(folder)
        if any(low == e or low.startswith(e + "\\") for e in self._excluded):
            return True
        root = next((r for r in self._roots if low == norm(r) or low.startswith(norm(r) + "\\")), None)
        if root is None:
            return True
        # Only the part below the root counts: the root itself may live under e.g. AppData.
        for part in Path(folder).relative_to(root).parts if low != norm(root) else ():
            if part.lower() in config.SKIP_DIRS or part.startswith((".", "$", "~")):
                return True
        return False

    def _start_observer(self, roots: list[str], collector: _Collector) -> None:
        from watchdog.events import FileSystemEventHandler
        from watchdog.observers import Observer

        own = norm(str(self.db_path))

        class Handler(FileSystemEventHandler):
            def on_any_event(self, event):
                if event.event_type in ("opened", "closed", "closed_no_write"):
                    return
                if norm(event.src_path).startswith(own):      # our own index.db / -wal writes
                    return
                collector.mark(event.src_path, event.is_directory)
                dest = getattr(event, "dest_path", "")
                if dest:
                    collector.mark(dest, event.is_directory)

        self.observer = Observer()
        handler = Handler()
        for root in roots:
            if os.path.isdir(root):
                self.observer.schedule(handler, root, recursive=True)
        self.observer.start()

    def run(self) -> None:
        """Blocking loop (use start() to run it in a background thread)."""
        db = dbm.connect(self.db_path)
        roots = dbm.roots(db)
        self._roots = roots
        self._excluded = [norm(e) for e in dbm.excludes(db)]
        collector = _Collector(self._ignored)
        self._start_observer(roots, collector)
        stats = index_roots(db, roots)                   # catch up on changes made while off
        self.report(stats)
        last_full = time.time()
        try:
            while not self._stop.is_set():
                self._stop.wait(1.0)
                ready = collector.take_quiet(self.quiet)
                if ready:
                    self.report(index_roots(db, roots, only=ready))
                if time.time() - last_full >= self.reconcile_every:
                    self.report(index_roots(db, roots))
                    last_full = time.time()
        finally:
            if self.observer:
                self.observer.stop()
                self.observer.join(timeout=5)
            db.close()

    def start(self) -> None:
        self._thread = threading.Thread(target=self.run, name="deskfind-watch", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=10)


def describe_events(stats: IndexStats, pretty) -> list[str]:
    symbols = {"added": "+", "moved": ">", "renamed": "~", "modified": "*", "deleted": "-"}
    lines = []
    for action, path, old in stats.events[:50]:
        line = f"  {symbols.get(action, '?')} {action:<8} {pretty(path)}"
        if old and action in {"moved", "renamed"}:
            line += f"   (was {pretty(old)})"
        lines.append(line)
    if len(stats.events) > 50:
        lines.append(f"  ... and {len(stats.events) - 50} more changes")
    return lines
