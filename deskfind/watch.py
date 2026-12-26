# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Navadeep Pantulwar
"""Live updates: notice new, moved and deleted files within seconds.

Windows reports changes per folder (ReadDirectoryChangesW, via watchdog). Those reports
can be dropped when many arrive at once, so the watcher never trusts them for details:
it only collects *which folders changed*, waits until they are quiet, then rescans just
those folders (move detection, events and indexing all come from the normal scanner).
A full reconcile scan runs periodically and catches anything that was missed.

Two processes keep it light enough to run all day:
  watcher  (this module, a few tens of MB)  watches folders, never loads the model
  worker   (`deskfind _worker`)             reads + embeds; started on demand and closed
                                            after a few idle minutes, which hands its
                                            ~1-2 GB back to Windows (unloading a model
                                            inside a process does not)
With `deskfind ocr auto on` the watcher also transcribes handwritten scans while you are
away from the PC (autoocr.py).
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from . import config, db as dbm
from .db import norm

log = logging.getLogger("deskfind.watch")

BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
CREATE_NO_WINDOW = 0x08000000
LOCK_OFFSET = 4096


class _Collector:
    def __init__(self, ignore):
        self.dirty: dict[str, float] = {}
        self.first = 0.0
        self.lock = threading.Lock()
        self.ignore = ignore

    def mark(self, path: str, is_dir: bool) -> None:
        folder = path if is_dir else os.path.dirname(path)
        if self.ignore(folder):
            return
        with self.lock:
            if not self.dirty:
                self.first = time.time()
            self.dirty[folder] = time.time()
            if is_dir:                                   # a folder appeared/vanished: its parent changed
                self.dirty[os.path.dirname(folder.rstrip("\\/"))] = time.time()

    def take_quiet(self, quiet: float, max_wait: float = 60.0) -> list[str]:
        now = time.time()
        with self.lock:
            if not self.dirty:
                return []
            busy = any(now - t < quiet for t in self.dirty.values())
            if busy and now - self.first < max_wait:
                return []                                # still busy (a big copy): wait for calm
            ready = list(self.dirty)
            self.dirty.clear()
        ready.sort(key=len)                              # keep only top-most folders
        out: list[str] = []
        for d in ready:
            nd = norm(d)
            if not any(nd == norm(o) or nd.startswith(norm(o) + "\\") for o in out):
                out.append(d)
        return out


# --- single instance ------------------------------------------------------------------------
class InstanceLock:
    """One watcher per index: a locked file next to index.db holding the watcher's PID."""

    def __init__(self, db_path: Path):
        self.path = Path(db_path).with_name("watch.lock")
        self._fh = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+")
        try:
            if sys.platform == "win32":
                import msvcrt

                fh.seek(LOCK_OFFSET)                     # lock past the PID so others can read it
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return False
        fh.seek(0)
        fh.truncate()
        fh.write(str(os.getpid()))
        fh.flush()
        self._fh = fh
        return True

    def release(self) -> None:
        if self._fh:
            try:
                if sys.platform == "win32":
                    import msvcrt

                    self._fh.seek(LOCK_OFFSET)
                    msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
            self._fh.close()
            self._fh = None

    def holder_pid(self) -> int | None:
        """PID of the running watcher, or None if none is running."""
        if not self.path.exists():
            return None
        probe = InstanceLock.__new__(InstanceLock)
        probe.path, probe._fh = self.path, None
        if probe.acquire():                              # we could lock it: nobody holds it
            probe.release()
            return None
        try:
            return int(self.path.read_text().strip() or 0) or None
        except (OSError, ValueError):
            return None


# --- the worker process ------------------------------------------------------------------------
class Worker:
    """Runs index_roots in a child process; closed when idle to give its memory back."""

    def __init__(self, db_path: Path, background: bool):
        self.db_path = Path(db_path)
        self.background = background
        self.proc: subprocess.Popen | None = None
        self.last_used = 0.0

    def _start(self) -> None:
        env = dict(os.environ)
        if self.background:                              # leave CPU for whatever you are doing
            threads = str(max(1, min(4, (os.cpu_count() or 4) // 4)))
            env.update(OMP_NUM_THREADS=threads, MKL_NUM_THREADS=threads)
        env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(Path(__file__).resolve().parents[1]),
                                                          env.get("PYTHONPATH")]))
        env["PYTHONIOENCODING"] = "utf-8"
        flags = 0
        if sys.platform == "win32":
            flags = CREATE_NO_WINDOW | (BELOW_NORMAL_PRIORITY_CLASS if self.background else 0)
        self.proc = subprocess.Popen(
            config.cli_argv("--db", str(self.db_path), "_worker"),   # console process + no window: reliable pipes
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", env=env, creationflags=flags)
        log.info("worker started (pid %s)", self.proc.pid)

    def run(self, only: list[str] | None):
        if self.proc is None or self.proc.poll() is not None:
            self._start()
        self.proc.stdin.write(json.dumps({"only": only}) + "\n")
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        self.last_used = time.time()
        if not line:
            code = self.proc.wait()
            self.proc = None
            raise RuntimeError(f"worker exited (code {code})")
        reply = json.loads(line)
        if "error" in reply:
            raise RuntimeError(reply["error"])
        return SimpleNamespace(events=[tuple(e) for e in reply["events"]], summary=lambda: reply["summary"])

    def close_if_idle(self, idle_seconds: float) -> None:
        if self.proc and time.time() - self.last_used >= idle_seconds:
            self.close()
            log.info("worker closed after %.0f idle minutes (memory returned)", idle_seconds / 60)

    def close(self) -> None:
        if self.proc:
            try:
                self.proc.stdin.close()
                self.proc.wait(timeout=30)
            except Exception:
                self.proc.kill()
            self.proc = None


def worker_main(db_path: Path) -> int:
    """`deskfind _worker`: index requests on stdin (JSON lines), results on stdout."""
    from .indexer import index_roots

    db = dbm.connect(db_path)
    for line in sys.stdin:
        try:
            req = json.loads(line)
            stats = index_roots(db, dbm.roots(db), only=req.get("only"))
            reply = {"events": stats.events, "summary": stats.summary()}
        except Exception as err:                         # report, keep serving
            reply = {"error": f"{type(err).__name__}: {err}"}
        sys.stdout.write(json.dumps(reply) + "\n")
        sys.stdout.flush()
    db.close()
    return 0


# --- the watcher ---------------------------------------------------------------------------------
class Watcher:
    def __init__(self, db_path: Path, quiet_seconds: float = 2.0, reconcile_minutes: float = 15.0,
                 report=None, idle_minutes: float = 5.0, background: bool = False):
        self.db_path = Path(db_path)
        self.quiet = quiet_seconds
        self.reconcile_every = reconcile_minutes * 60
        self.idle = idle_minutes * 60
        self.background = background
        self.report = report or (lambda stats: None)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.observer = None
        self.lock = InstanceLock(self.db_path)
        self.worker = Worker(self.db_path, background)

    # Which paths are worth a rescan: same rules as the scanner.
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

        base = self.db_path.parent
        own = tuple(norm(str(base / n)) for n in (self.db_path.name, "watch.log", "watch.lock", "watch.err"))

        class Handler(FileSystemEventHandler):
            def on_any_event(self, event):
                if event.event_type in ("opened", "closed", "closed_no_write"):
                    return
                if norm(event.src_path).startswith(own):      # our own index.db(-wal), log, lock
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

    def _index(self, only=None) -> None:
        try:
            stats = self.worker.run(only)
        except Exception as err:
            log.error("indexing failed: %s", err)
            return
        if stats.events:
            log.info("%d change(s): %s", len(stats.events), stats.summary())
        self.report(stats)

    def run(self) -> None:
        """Blocking loop (use start() to run it in a background thread)."""
        if not self.lock.acquire():
            raise RuntimeError(f"another watcher is already running (pid {self.lock.holder_pid()})")
        log.info("lock taken (pid %s)", os.getpid())
        db = dbm.connect(self.db_path)
        roots = dbm.roots(db)
        self._roots = roots
        self._excluded = [norm(e) for e in dbm.excludes(db)]
        db.close()
        collector = _Collector(self._ignored)
        from .autoocr import AutoOcr

        # Handwritten scans read while you were away get indexed like any other change.
        self.auto = AutoOcr(self.db_path, on_finished=lambda paths: [collector.mark(p, False) for p in paths])
        try:
            self._start_observer(roots, collector)
            log.info("watching %s", ", ".join(roots))
            self._index()                                # catch up on changes made while off
            last_full = time.time()
            while not self._stop.is_set():
                self._stop.wait(1.0)
                ready = collector.take_quiet(self.quiet)
                if ready:
                    self._index(ready)
                if time.time() - last_full >= self.reconcile_every:
                    self._index()
                    last_full = time.time()
                self.worker.close_if_idle(self.idle)
                self.auto.tick()                         # idle-time handwriting OCR, if turned on
        finally:
            self.auto.stop()
            if self.observer:
                self.observer.stop()
                self.observer.join(timeout=5)
            self.worker.close()
            self.lock.release()

    def start(self) -> None:
        self._thread = threading.Thread(target=self.run, name="deskfind-watch", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=30)


def set_low_priority() -> None:
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.windll.kernel32
        k32.GetCurrentProcess.restype = wintypes.HANDLE      # a 64-bit pseudo-handle, not an int
        k32.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k32.SetPriorityClass(k32.GetCurrentProcess(), BELOW_NORMAL_PRIORITY_CLASS)


def log_to_file(db_path: Path) -> Path:
    from logging.handlers import RotatingFileHandler

    path = Path(db_path).with_name("watch.log")
    path.parent.mkdir(parents=True, exist_ok=True)      # a fresh --db folder may not exist yet
    handler = RotatingFileHandler(path, maxBytes=1_000_000, backupCount=2, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S"))
    root = logging.getLogger("deskfind")
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    return path


# --- start at login (per user, no admin) ---------------------------------------------------------
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE = "deskfind watcher"


def autostart_command(db_path: Path, command: str = "watch") -> str:
    """pythonw (no console window) + this checkout on sys.path, so no install is needed.

    command: 'tray' (the app: search box + watcher) or 'watch' (the watcher alone).
    """
    if config.FROZEN:                                    # the installed app
        return f'"{config.APP_DIR / "deskfind-app.exe"}" --db "{db_path}" {command} --background'
    exe = Path(sys.executable)
    pyw = exe.with_name("pythonw.exe") if exe.with_name("pythonw.exe").exists() else exe
    pkg_parent = str(Path(__file__).resolve().parents[1])
    code = (f"import sys; sys.path.insert(0, {pkg_parent!r}); from deskfind.cli import main; "
            f"main(['--db', {str(db_path)!r}, {command!r}, '--background'])")
    return f'"{pyw}" -c "{code}"'


def autostart_get(key: str = RUN_KEY, value: str = RUN_VALUE) -> str | None:
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
            return winreg.QueryValueEx(k, value)[0]
    except OSError:
        return None


def autostart_set(command: str, key: str = RUN_KEY, value: str = RUN_VALUE) -> None:
    import winreg

    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key) as k:
        winreg.SetValueEx(k, value, 0, winreg.REG_SZ, command)


def autostart_remove(key: str = RUN_KEY, value: str = RUN_VALUE) -> bool:
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key, 0, winreg.KEY_SET_VALUE) as k:
            winreg.DeleteValue(k, value)
        return True
    except OSError:
        return False


def describe_events(stats, pretty) -> list[str]:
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
