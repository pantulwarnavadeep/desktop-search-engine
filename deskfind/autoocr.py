# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Navadeep Pantulwar
"""Idle-time handwriting OCR, run by the watcher (`deskfind ocr auto on`).

A vision model needs about 5 GB of RAM, too much to hold while you work. So, like the
Windows Search indexer, this backs off while you use the PC and catches up when you
don't. Every minute the watcher checks:

  * nothing typed or clicked for OCR_AUTO_IDLE_MINUTES (10)
  * plugged in, and no full-screen app, game or presentation
  * enough free RAM: 5 GB to load the model, 1.5 GB if it is already loaded
  * handwritten scans waiting in the chosen folders (Desktop by default)

Then it loads the model in LM Studio (`lms load`), reads pages one at a time and saves
each one, and stops before the next page as soon as you touch the keyboard or mouse,
RAM gets low, or you unplug. Whatever it loaded or started, it unloads and stops again,
even after a crash (remembered in the index and cleaned up at the next start).
Finished files are then indexed by the watcher's normal worker.
"""
from __future__ import annotations

import ctypes
import json
import logging
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import config, db as dbm, handwriting, ocr
from .places import known_folders

log = logging.getLogger("deskfind.autoocr")

CREATE_NO_WINDOW = 0x08000000
BACKOFF_SECONDS = 30 * 60            # after low memory or an error: don't reload the model every minute


# --- what the PC is doing ---------------------------------------------------------------------------
def idle_seconds() -> float | None:
    """Seconds since the last keyboard or mouse input in this login session."""
    if sys.platform != "win32":
        return None
    from ctypes import wintypes

    class LASTINPUTINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]

    info = LASTINPUTINFO(ctypes.sizeof(LASTINPUTINFO), 0)
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
        return None
    k32 = ctypes.windll.kernel32
    k32.GetTickCount.restype = wintypes.DWORD
    return ((k32.GetTickCount() - info.dwTime) & 0xFFFFFFFF) / 1000


def on_battery() -> bool:
    try:
        import psutil

        battery = psutil.sensors_battery()
        return bool(battery and not battery.power_plugged)
    except Exception:
        return False


_BUSY = {2: "a full-screen app is open", 3: "a full-screen game is running",
         4: "presentation mode is on", 7: "a full-screen app is open"}


def screen_busy() -> str | None:
    """Why Windows would hold back notifications now (full screen, game, presenting), else None."""
    if sys.platform != "win32":
        return None
    state = ctypes.c_int(0)
    try:
        if ctypes.windll.shell32.SHQueryUserNotificationState(ctypes.byref(state)) != 0:
            return None
    except Exception:
        return None
    return _BUSY.get(state.value)


class Probes:
    """The machine's state; tests pass their own."""

    def idle_seconds(self):
        return idle_seconds()

    def on_battery(self):
        return on_battery()

    def screen_busy(self):
        return screen_busy()

    def free_gb(self):
        return ocr.free_memory_gb()


# --- LM Studio --------------------------------------------------------------------------------------
class LmStudio:
    """Just enough of LM Studio's `lms` command to load a model for a while and unload it again."""

    def __init__(self, exe: str | None = None):
        default = Path.home() / ".lmstudio" / "bin" / ("lms.exe" if sys.platform == "win32" else "lms")
        self.exe = exe or shutil.which("lms") or (str(default) if default.exists() else None)

    def available(self) -> bool:
        return bool(self.exe)

    def _run(self, *args: str, timeout: float = 60):
        return subprocess.run([self.exe, *args], capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=timeout,
                              creationflags=CREATE_NO_WINDOW if sys.platform == "win32" else 0)

    def _json(self, *args: str):
        try:
            return json.loads(self._run(*args, "--json").stdout or "null")
        except Exception:
            return None

    def server_running(self) -> bool:
        return bool((self._json("server", "status") or {}).get("running"))

    def start_server(self) -> bool:
        return self._run("server", "start").returncode == 0

    def stop_server(self) -> None:
        self._run("server", "stop")

    def loaded(self) -> set[str]:
        names = set()
        for m in self._json("ps") or []:
            if isinstance(m, dict):
                names |= {str(m[k]) for k in ("identifier", "modelKey", "path") if m.get(k)}
        return names

    def load(self, model: str) -> bool:
        return self._run("load", model, *config.VISION_LOAD_ARGS, "-y", timeout=600).returncode == 0

    def unload(self, model: str) -> None:
        self._run("unload", model)


# --- settings ---------------------------------------------------------------------------------------
def default_scope() -> list[str]:
    desktop = known_folders().get("desktop")
    return [desktop] if desktop else []


def settings(db) -> tuple[bool, list[str]]:
    on = dbm.get_meta(db, "ocr_auto") == "on"
    scope = json.loads(dbm.get_meta(db, "ocr_auto_scope") or "[]") or default_scope()
    return on, scope


def set_settings(db, on: bool, scope: list[str] | None = None) -> None:
    dbm.set_meta(db, "ocr_auto", "on" if on else "off")
    if scope is not None:
        dbm.set_meta(db, "ocr_auto_scope", json.dumps(scope))


def last_run(db) -> dict | None:
    raw = dbm.get_meta(db, "ocr_auto_last")
    return json.loads(raw) if raw else None


# --- deciding -------------------------------------------------------------------------------------
@dataclass
class Plan:
    blocker: str | None                      # why it can't run now; None = go
    scans: list = field(default_factory=list)
    url: str = config.VISION_URL
    model: str | None = None
    need_load: bool = False
    free_gb: float | None = None
    idle: float | None = None


def make_plan(db, probes: Probes, lms: LmStudio, idle_minutes: float = config.OCR_AUTO_IDLE_MINUTES) -> Plan:
    on, scope = settings(db)
    if not on:
        return Plan("turned off ('deskfind ocr auto on' to start)")
    plan = Plan(None, url=dbm.get_meta(db, "vision_url") or config.VISION_URL,
                model=dbm.get_meta(db, "vision_model"))
    if not plan.model:
        plan.blocker = "no vision model chosen yet: run 'deskfind ocr' once by hand"
        return plan
    plan.idle = probes.idle_seconds()
    if plan.idle is None:
        plan.blocker = "can't tell whether you are using the PC"
    elif plan.idle < idle_minutes * 60:
        plan.blocker = f"you are using the PC (waits for {idle_minutes:g} idle minutes)"
    elif probes.on_battery():
        plan.blocker = "on battery"
    elif busy := probes.screen_busy():
        plan.blocker = busy
    if plan.blocker:
        return plan
    plan.scans = handwriting.waiting(db, scope, config.VISION_MAX_PAGES)   # opens the PDFs: only when idle
    if not plan.scans:
        plan.blocker = "nothing waiting"
        return plan
    if lms.available():
        plan.need_load = not (lms.server_running() and plan.model in lms.loaded())
    elif plan.model not in ocr.vision_models(plan.url):     # e.g. Ollama: loads on first request
        plan.blocker = f"{plan.model} is not served at {plan.url} and LM Studio's 'lms' was not found"
        return plan
    plan.free_gb = probes.free_gb()
    need = config.OCR_AUTO_LOAD_GB if plan.need_load else config.OCR_AUTO_RUN_GB
    if plan.free_gb is not None and plan.free_gb < need:
        plan.blocker = f"only {plan.free_gb:.1f} GB of RAM free (needs {need:g} GB)"
    return plan


# --- running --------------------------------------------------------------------------------------
class AutoOcr:
    """Owned by the Watcher: `tick()` every loop, `stop()` on exit."""

    def __init__(self, db_path: Path, on_finished=None, probes: Probes | None = None,
                 lms: LmStudio | None = None, check_every: float = config.OCR_AUTO_CHECK_SECONDS,
                 idle_minutes: float = config.OCR_AUTO_IDLE_MINUTES):
        self.db_path = Path(db_path)
        self.on_finished = on_finished or (lambda paths: None)
        self.probes = probes or Probes()
        self.lms = lms or LmStudio()
        self.check_every = check_every
        self.idle_minutes = idle_minutes
        self.next_check = time.time() + check_every
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._said = None

    def busy(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def tick(self) -> None:
        if self.busy() or time.time() < self.next_check or self._stop.is_set():
            return
        self.next_check = time.time() + self.check_every
        try:
            self.check()
        except Exception as err:                             # never take the watcher down
            log.error("handwriting OCR check failed: %s", err)

    def check(self, wait: bool = False) -> Plan:
        db = dbm.connect(self.db_path)
        try:
            self._release(db)                                # a model left loaded by a crashed run
            plan = make_plan(db, self.probes, self.lms, self.idle_minutes)
        finally:
            db.close()
        if plan.blocker:
            if plan.blocker != self._said and "using the PC" not in plan.blocker:
                log.info("handwriting OCR waiting: %s", plan.blocker)
            self._said = plan.blocker
            return plan
        self._said = None
        self._thread = threading.Thread(target=self._session, args=(plan,), name="deskfind-ocr", daemon=True)
        self._thread.start()
        if wait:
            self._thread.join()
        return plan

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout)

    # The model and server this process started, written down so a crash can't strand 5 GB.
    def _own(self, db, owned: dict) -> None:
        dbm.set_meta(db, "ocr_auto_owned", json.dumps(owned))
        db.commit()

    def _release(self, db, force: bool = False) -> None:
        raw = dbm.get_meta(db, "ocr_auto_owned")
        if not raw or (self.busy() and not force):
            return
        owned = json.loads(raw)
        try:
            if owned.get("model"):
                self.lms.unload(owned["model"])
                log.info("unloaded %s", owned["model"])
            if owned.get("server"):
                self.lms.stop_server()
        except Exception as err:
            log.error("could not unload the vision model: %s", err)
        db.execute("DELETE FROM meta WHERE key = 'ocr_auto_owned'")
        db.commit()

    def _session(self, plan: Plan) -> None:
        started = time.monotonic()
        db = dbm.connect(self.db_path)
        result = handwriting.RunResult()
        owned: dict = {}
        try:
            pages = sum(s.pages_left for s in plan.scans if s.pages is not None)
            log.info("handwriting OCR starting: %d scan(s), about %d page(s)", len(plan.scans), pages)
            if plan.need_load:
                if not self.lms.server_running():
                    if not self.lms.start_server():
                        raise RuntimeError("could not start LM Studio's server")
                    owned["server"] = True
                    self._own(db, owned)
                owned["model"] = plan.model                  # before loading: a half-load is unloaded too
                self._own(db, owned)
                if not self.lms.load(plan.model):
                    raise RuntimeError(f"could not load {plan.model}")

            def should_stop() -> str | None:
                if self._stop.is_set():
                    return "the watcher stopped"
                if dbm.get_meta(db, "ocr_auto") != "on":
                    return "turned off"
                # Untouched, idle time keeps growing from what it was at the start; any key
                # or mouse input resets it, so it falls behind.
                idle = self.probes.idle_seconds()
                if idle is not None and idle < (plan.idle or 0) + (time.monotonic() - started) - 2:
                    return "you came back"
                if self.probes.on_battery():
                    return "unplugged"
                return self.probes.screen_busy()

            result = handwriting.transcribe(db, plan.scans, plan.url, plan.model, config.VISION_MAX_PAGES,
                                            should_stop=should_stop, min_free_gb=config.OCR_AUTO_MIN_GB,
                                            say=log.info)
        except Exception as err:
            result.stopped = f"error: {err}"
        finally:
            self._release(db, force=True)
            ended = result.stopped or "all done"
            if result.stopped and ("memory" in result.stopped or result.stopped.startswith("error")):
                self.next_check = time.time() + BACKOFF_SECONDS
            dbm.set_meta(db, "ocr_auto_last", json.dumps({
                "time": time.time(), "pages": result.pages, "finished": len(result.finished), "ended": ended}))
            db.commit()
            db.close()
            log.info("handwriting OCR: %d page(s), %d file(s) finished; %s", result.pages,
                     len(result.finished), ended)
        if result.finished:
            self.on_finished(result.finished)                # the watcher indexes them
