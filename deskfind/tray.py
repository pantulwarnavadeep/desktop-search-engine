# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Navadeep Pantulwar
"""The desktop app: a tray icon, a search box on a global shortcut, and the live watcher.

One process does everything:
  * the search box (Alt+Space by default) asks the same Session as `deskfind chat`, so
    follow-ups work: "only pdfs", "more", "similar to 2", "recent changes"
  * searches run on one worker thread, so the window never freezes
  * the watcher (live updates + idle-time handwriting OCR) runs on its own thread
  * the search model is unloaded after a few idle minutes and reloads in ~0.3 s
Starting it a second time just shows the first one's search box.
"""
from __future__ import annotations

import collections
import ctypes
import html
import logging
import os
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QEvent, QObject, QPoint, QSettings, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QColor, QCursor, QFont, QFontMetrics, QGuiApplication, QIcon, QPainter, QPen, QPixmap
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (QApplication, QButtonGroup, QCheckBox, QDialog, QDialogButtonBox, QFileDialog,
                               QFrame, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem, QMenu,
                               QPushButton, QRadioButton, QSizePolicy, QSystemTrayIcon, QToolButton, QVBoxLayout,
                               QWidget)

from . import config, db as dbm
from .places import pretty

log = logging.getLogger("deskfind.tray")

DEFAULT_HOTKEY = "alt+space"
FALLBACK_HOTKEY = "ctrl+shift+space"
MODEL_IDLE_MINUTES = 10                  # unload the search model after this long without a search
WM_HOTKEY = 0x0312
HOTKEY_ID = 0xDF01


# --- global shortcut ---------------------------------------------------------------------------
_MODS = {"alt": 0x1, "ctrl": 0x2, "control": 0x2, "shift": 0x4, "win": 0x8}
_KEYS = {"space": 0x20, "enter": 0x0D, "tab": 0x09, "backquote": 0xC0, "`": 0xC0}
_KEYS.update({f"f{i}": 0x6F + i for i in range(1, 25)})
_KEYS.update({c: ord(c.upper()) for c in "abcdefghijklmnopqrstuvwxyz0123456789"})


def parse_hotkey(text: str) -> tuple[int, int]:
    """'alt+space' -> (modifier flags, virtual-key code) for RegisterHotKey."""
    parts = [p for p in text.lower().replace(" ", "").split("+") if p]
    mods = [p for p in parts if p in _MODS]
    keys = [p for p in parts if p not in _MODS]
    if not mods or len(keys) != 1 or keys[0] not in _KEYS:
        raise ValueError(f"not a shortcut I can register: {text!r} (try e.g. alt+space, ctrl+shift+f)")
    flags = 0
    for m in mods:
        flags |= _MODS[m]
    return flags, _KEYS[keys[0]]


def hotkey_label(text: str) -> str:
    return "+".join(p.capitalize() if len(p) > 1 else p.upper() for p in text.lower().split("+"))


def register_hotkey(hwnd: int, text: str) -> bool:
    if sys.platform != "win32":
        return False
    mods, vk = parse_hotkey(text)
    user32 = ctypes.windll.user32
    user32.UnregisterHotKey(ctypes.c_void_p(hwnd), HOTKEY_ID)
    return bool(user32.RegisterHotKey(ctypes.c_void_p(hwnd), HOTKEY_ID, mods | 0x4000, vk))   # 0x4000: no repeat


# --- the search engine on its own thread ---------------------------------------------------------
class Engine(QObject):
    """Owns the Session. Every call runs on one worker thread; answers come back as signals."""

    replied = Signal(int, object)        # request id, Reply (or an Exception)
    status = Signal(str)
    progress = Signal(str)               # while looking inside files: what it is reading

    def __init__(self, db_path: Path, sync: bool = False, session_factory=None):
        super().__init__()
        self.db_path = Path(db_path)
        self._pool = None if sync else ThreadPoolExecutor(1, thread_name_prefix="deskfind-search")
        self._factory = session_factory
        self.session = None
        self.last_used = time.time()
        self._next = 0
        self._cancel = threading.Event()

    def _submit(self, fn, *args) -> None:
        if self._pool is None:
            fn(*args)
        else:
            self._pool.submit(fn, *args)

    def start(self) -> None:
        self._submit(self._load)

    def _load(self) -> None:
        if self.session is not None:
            return
        try:
            if self._factory:
                self.session = self._factory()
            else:
                from .search import Searcher
                from .session import Session

                self.session = Session(Searcher(dbm.connect(self.db_path)))
            self.status.emit(f"{self.session.searcher.n:,} files indexed")
        except Exception as err:                                  # e.g. no index yet
            log.exception("could not load the index")
            self.status.emit(f"Could not load the index: {err}")

    def _request(self, what: str, call) -> int:
        self._next += 1
        self._cancel = threading.Event()
        self._submit(self._run, self._next, what, call, self._cancel)
        return self._next

    def ask(self, text: str, folder: str | None = None) -> int:
        return self._request(text, lambda s, cancel: s.handle(text, folder=folder))

    def inside(self, phrase: str, paths: list[str] | None = None, again: bool = False) -> int:
        """Look inside files; `again`: instead of the last look-inside (other words, same files)."""
        def call(s, cancel):
            if again and s._back:
                s.back()
            return s.inside(phrase, paths, progress=self._progress, cancel=cancel)
        return self._request(f"inside: {phrase}", call)

    def with_handwriting(self) -> int:
        return self._request("read handwriting", lambda s, cancel: s.with_handwriting(self._progress, cancel))

    def back(self) -> int:
        return self._request("back", lambda s, cancel: s.back())

    def cancel(self) -> None:
        self._cancel.set()

    def _progress(self, done: int, total: int, name: str, detail: str) -> None:
        if name:
            self.progress.emit(f"Reading {done + 1} of {total}: {name}" + (f" ({detail})" if detail else ""))
        else:
            self.progress.emit("Looking for the words...")

    def _run(self, request: int, what: str, call, cancel) -> None:
        self.last_used = time.time()
        self._load()
        try:
            reply = call(self.session, cancel) if self.session else RuntimeError("no index loaded")
        except Exception as err:
            log.exception("search failed: %s", what)
            reply = err
        self.replied.emit(request, reply)

    def release_model_if_idle(self, minutes: float = MODEL_IDLE_MINUTES) -> None:
        if self.session and time.time() - self.last_used > minutes * 60:
            embedder = self.session.searcher.embedder
            if getattr(embedder, "loaded", False):
                self._submit(embedder.release)
                log.info("search model unloaded after %d idle minutes", minutes)

    def shutdown(self) -> None:
        if self._pool:
            self._pool.shutdown(wait=False, cancel_futures=True)


# --- speaking instead of typing ------------------------------------------------------------------
class Listener(QObject):
    """Microphone -> text on a worker thread (deskfind.voice); answers come back as signals.

    start() listens until you pause; finish() (the mic again, or Ctrl+M) stops early and still
    writes down what was said; cancel() (Esc, hiding the box) throws it away."""

    state = Signal(str)                  # "listening", "thinking", "idle"
    heard = Signal(str)                  # the query, tidied
    failed = Signal(str)                 # what went wrong, in words for the user

    def __init__(self, language: str = "en", microphone_factory=None, transcriber=None):
        super().__init__()
        self.language = language
        self._microphone_factory = microphone_factory
        self._transcriber = transcriber
        self._stop = threading.Event()
        self._cancelled = False
        self._thread: threading.Thread | None = None

    @property
    def busy(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def transcriber(self):
        if self._transcriber is None:
            from .voice import Transcriber

            self._transcriber = Transcriber(self.language)
        return self._transcriber

    def start(self) -> None:
        if self.busy:
            return
        self._stop.clear()
        self._cancelled = False
        self._thread = threading.Thread(target=self._run, name="deskfind-voice", daemon=True)
        self._thread.start()

    def finish(self) -> None:
        self._stop.set()

    def cancel(self) -> None:
        if self.busy:
            self._cancelled = True
            self._stop.set()

    def toggle(self) -> None:
        self.finish() if self.busy else self.start()

    def _run(self) -> None:
        from . import voice

        try:
            mic = self._microphone_factory() if self._microphone_factory else voice.Microphone()
            self.state.emit("listening")
            audio, ep = mic.record(self._stop)
            if self._cancelled:
                return
            heard = None
            if ep.heard_speech:
                self.state.emit("thinking")
                heard = self.transcriber().transcribe(audio)
                log.info("heard %r in %.2f s (no speech %.0f%%)", heard.text, heard.seconds, heard.no_speech * 100)
            if self._cancelled:
                return
            problem = voice.explain(ep, heard)
            if problem:
                self.failed.emit(problem)
            else:
                self.heard.emit(voice.tidy(heard.text))
        except voice.VoiceUnavailable as err:
            self.failed.emit(str(err))
        except Exception as err:                                  # a broken audio driver, say
            log.exception("voice input failed")
            self.failed.emit(f"Voice input failed: {err}")
        finally:
            self.state.emit("idle")

    def release_if_idle(self, minutes: float = MODEL_IDLE_MINUTES) -> None:
        t = self._transcriber
        if t is not None and getattr(t, "loaded", False) and not self.busy and time.time() - t.last_used > minutes * 60:
            t.release()
            log.info("speech model unloaded after %d idle minutes", minutes)


def mic_icon(color: str, size: int = 20) -> QIcon:
    """A small microphone, painted (no image files to ship)."""
    pix = QPixmap(size * 2, size * 2)                             # drawn at 2x: sharp on high-DPI screens
    pix.setDevicePixelRatio(2)
    pix.fill(Qt.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.Antialiasing)
    pen = QPen(QColor(color), size * 0.09)
    pen.setCapStyle(Qt.RoundCap)
    p.setPen(pen)
    p.setBrush(QColor(color))
    w = size * 0.3
    p.drawRoundedRect(int((size - w) / 2), int(size * 0.1), int(w), int(size * 0.5), w / 2, w / 2)   # capsule
    p.setBrush(Qt.NoBrush)
    p.drawArc(int(size * 0.24), int(size * 0.2), int(size * 0.52), int(size * 0.52), 200 * 16, 140 * 16)
    p.drawLine(int(size / 2), int(size * 0.72), int(size / 2), int(size * 0.88))                     # stand
    p.drawLine(int(size * 0.36), int(size * 0.88), int(size * 0.64), int(size * 0.88))
    p.end()
    return QIcon(pix)


# --- the search window -------------------------------------------------------------------------
def _when(ts: float | None) -> str:
    return datetime.fromtimestamp(ts).strftime("%d %b %Y") if ts else ""


def _size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return ""


NOTES = {"handwritten": "handwritten scan: found by name and date until OCR reads it",
         "ocr": "text read by OCR", "transcript": "handwriting transcript",
         "cloud": "online-only file: name and date only", "secret": "not read (looks private)"}


def dark_mode() -> bool:
    try:
        return QGuiApplication.styleHints().colorScheme() == Qt.ColorScheme.Dark
    except Exception:
        return False


def stylesheet(dark: bool) -> str:
    c = (dict(bg="#1f1f1f", panel="#2a2a2a", text="#f2f2f2", dim="#a6a6a6", line="#3a3a3a", sel="#0b5cad",
              accent="#4ea1ff") if dark else
         dict(bg="#ffffff", panel="#f5f5f5", text="#1b1b1b", dim="#666666", line="#dcdcdc", sel="#cfe3ff",
              accent="#0a64c8"))
    return f"""
    #panel {{ background: {c['bg']}; border: 1px solid {c['line']}; border-radius: 10px; }}
    QLineEdit {{ background: {c['panel']}; color: {c['text']}; border: 1px solid {c['line']}; border-radius: 8px;
                 padding: 10px 12px; font-size: 17px; selection-background-color: {c['sel']}; }}
    QLineEdit:focus {{ border-color: {c['accent']}; }}
    QLabel {{ color: {c['dim']}; }}
    QListWidget {{ background: transparent; border: none; outline: none; color: {c['text']}; }}
    QListWidget::item {{ border-radius: 6px; margin: 1px 0; }}
    QListWidget::item:selected {{ background: {c['sel']}; }}
    QListWidget::item:hover:!selected {{ background: {c['panel']}; }}
    QToolButton#plus {{ background: {c['panel']}; color: {c['text']}; border: 1px solid {c['line']};
                        border-radius: 8px; font-size: 20px; min-width: 40px; min-height: 40px; }}
    QToolButton#plus:hover {{ border-color: {c['accent']}; }}
    QToolButton#plus::menu-indicator {{ image: none; }}
    QPushButton#scope {{ background: {c['sel']}; color: {c['text']}; border: none; border-radius: 12px;
                         padding: 4px 10px; font-size: 12px; }}
    QPushButton#scope:hover {{ background: {c['accent']}; color: #ffffff; }}
    QPushButton#action {{ background: transparent; color: {c['accent']}; border: 1px solid {c['line']};
                          border-radius: 6px; padding: 3px 10px; font-size: 12px; }}
    QPushButton#action:hover {{ border-color: {c['accent']}; }}
    """, c


# A typed command keeps working while looking inside files ("open 2", "back", ...).
_COMMAND_RE = re.compile(
    r"(?:open|show|reveal)(?:\s+(?:it|#?\d+))?(?:\s+in\s+(?:the\s+)?(?:folder|explorer))?"
    r"|(?:find\s+)?similar(?:\s+copies)?(?:\s+(?:to|of)\s+(?:it|#?\d+))?|history(?:\s+of\s+(?:it|#?\d+))?"
    r"|more|(?:also\s+)?read\s+(?:the\s+)?handwriting(?:\s+too)?", re.IGNORECASE)
KINDS = {"exact": "exact words", "words": "all the words", "close": "close spelling", "meaning": "closest in meaning"}


def folder_indexed(db_path: Path, folder: str) -> bool:
    from .indexer import _under

    db = dbm.connect(db_path)
    try:
        roots = dbm.roots(db)
    finally:
        db.close()
    return any(r.lower() == folder.lower() or _under(folder, r) for r in roots)


def files_in(folder: str) -> list[str]:
    """The readable files directly in a folder (for "look inside" on a dropped folder of files)."""
    from .inside import READABLE

    try:
        return sorted(str(f) for f in Path(folder).iterdir() if f.is_file()
                      and (f.suffix.lower() in READABLE or f.suffix.lower() in config.SUPPORTED))
    except OSError:
        return []


class SearchWindow(QWidget):
    """A Spotlight-style box: type, Enter to search, Enter again to open.

    Drag it by its edge or its text lines to move it; it opens there next time (also after a
    restart). Double-click the edge to put it back in the middle.

    Where it looks is shown as tags before the text box: a folder (the + button, Ctrl+O, or
    drop a folder on the box), files to look inside (+, or drop files), or "inside" the files
    just found (Ctrl+F, the Look inside button, or "the one that mentions ..."). Tags stack;
    ✕, Backspace in an empty box, or Esc go back one step."""

    index_folder = Signal(str)           # a folder chosen with + that is not indexed yet
    add_folders = Signal()               # + > Add folders to deskfind...

    def __init__(self, engine: Engine, hotkey: str = DEFAULT_HOTKEY, settings_path: Path | None = None,
                 listener: Listener | None = None):
        super().__init__(None, Qt.FramelessWindowHint | Qt.Tool | Qt.WindowStaysOnTopHint)
        self.engine = engine
        self.hotkey = hotkey
        path = settings_path or Path(engine.db_path).with_name("tray.ini")
        self.settings = QSettings(str(path), QSettings.IniFormat)   # a file: never waits on the index
        self._spot = None                                           # top-left the box is kept at
        self._drag = None                                           # cursor offset while dragging
        self._moved = False
        self._pending = None
        self._pending_scope = None           # the tag a pending look-inside answers, "back", or None
        self._last_text = None
        self._hide_after = False
        self._dialog = False                 # a file dialog is open: don't hide when we lose focus
        self.scopes: list[dict] = []         # tags: {"kind": folder|files|inside, "value", "label", "done"}
        self._shown = None                   # kind of the answer on show
        self._handwriting_files = 0
        self.setWindowTitle("deskfind")
        self.setAcceptDrops(True)
        self.setAttribute(Qt.WA_TranslucentBackground)
        css, self.colors = stylesheet(dark_mode())
        self.setStyleSheet(css)

        panel = QFrame(self, objectName="panel")
        panel.setCursor(Qt.SizeAllCursor)                         # the edge and text lines move the box
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(panel)
        box = self._box = QVBoxLayout(panel)
        box.setContentsMargins(12, 12, 12, 10)
        box.setSpacing(8)
        self.input = QLineEdit(placeholderText="Ask for a file, e.g. last lab manual I saved in nov")
        self.input.returnPressed.connect(self._enter)
        self.input.installEventFilter(self)
        self.listener = listener or Listener()
        self.voice_state = "idle"
        self._voice_note = False                                  # the footer shows a voice message
        self.mic = self.input.addAction(mic_icon(self.colors["dim"]), QLineEdit.TrailingPosition)
        self.mic.setToolTip("Speak instead of typing (Ctrl+M)")
        self.mic.triggered.connect(self.listen)
        self.listener.state.connect(self._voice_state, Qt.QueuedConnection)
        self.listener.heard.connect(self._voice_heard, Qt.QueuedConnection)
        self.listener.failed.connect(self._voice_failed, Qt.QueuedConnection)
        self.info = QLabel(wordWrap=True)
        self.info.setTextFormat(Qt.RichText)
        self.info.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)   # never soak up spare height
        self.list = QListWidget()
        self.list.setVerticalScrollMode(QListWidget.ScrollPerPixel)
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.list.itemActivated.connect(lambda item: self.act("open"))
        self.list.installEventFilter(self)
        self.list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.list.customContextMenuRequested.connect(self._menu)
        self.footer = QLabel(textFormat=Qt.RichText, wordWrap=True)   # a long status wraps, never widens the box
        self.footer.setStyleSheet("font-size: 11px;")
        self.plus = QToolButton(objectName="plus", text="+")
        self.plus.setToolTip("Search in a folder, or look inside files (Ctrl+O)")
        self.plus.setPopupMode(QToolButton.InstantPopup)
        self.plus.setCursor(Qt.PointingHandCursor)
        self.plus_menu = QMenu(self)
        self.plus_menu.aboutToShow.connect(self._fill_plus_menu)
        self.plus.setMenu(self.plus_menu)
        self.tags = QHBoxLayout()
        self.tags.setSpacing(4)
        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(self.plus)
        row.addLayout(self.tags)
        row.addWidget(self.input, 1)
        self.actions = QWidget()
        bar = QHBoxLayout(self.actions)
        bar.setContentsMargins(0, 0, 0, 0)
        bar.addStretch(1)
        self.look_btn = QPushButton("Look inside these files  (Ctrl+F)", objectName="action")
        self.look_btn.clicked.connect(self.look_inside)
        self.hand_btn = QPushButton(objectName="action")
        self.hand_btn.clicked.connect(self.read_handwriting)
        for b in (self.hand_btn, self.look_btn):
            b.setCursor(Qt.PointingHandCursor)
            bar.addWidget(b)
        self.actions.hide()
        box.addLayout(row)
        for w in (self.info, self.actions, self.list, self.footer):
            box.addWidget(w)
        for label in (self.info, self.footer):                    # a press there reaches the window: drag
            label.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.list.hide()
        self.info.hide()
        self._base = "Loading the index..."
        self.set_status(self._base)
        self.setFixedWidth(760)                                   # long text wraps or is cut; the box stays put
        self.resize(760, 120)
        # Queued: an answer is handled after ask() has returned and recorded which request it is.
        engine.replied.connect(self._show_reply, Qt.QueuedConnection)
        engine.status.connect(self._set_base, Qt.QueuedConnection)
        engine.progress.connect(self._reading, Qt.QueuedConnection)
        self.winId()                                              # a real window handle for the hotkey
        self._round_corners()

    # -- placement and focus ---------------------------------------------------------
    def _round_corners(self) -> None:
        if sys.platform == "win32":                               # Windows 11: native rounded corners
            pref = ctypes.c_int(2)
            try:
                ctypes.windll.dwmapi.DwmSetWindowAttribute(ctypes.c_void_p(int(self.winId())), 33,
                                                           ctypes.byref(pref), ctypes.sizeof(pref))
            except Exception:
                pass

    def saved_spot(self) -> QPoint | None:
        """Where the user last dragged the box, if that place is still on a screen."""
        try:
            x, y = (int(v) for v in str(self.settings.value("window/pos", "")).split(","))
        except ValueError:
            return None
        spot = QPoint(x, y)
        return spot if QGuiApplication.screenAt(spot + QPoint(40, 20)) else None   # monitor unplugged?

    def default_spot(self) -> QPoint:
        screen = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
        area = screen.availableGeometry()
        return QPoint(area.x() + (area.width() - self.width()) // 2, area.y() + area.height() // 5)

    def _place(self) -> None:
        """Go to the chosen spot, nudged so the whole box (results too) stays on its screen."""
        spot = self._spot or self.default_spot()
        screen = QGuiApplication.screenAt(spot + QPoint(40, 20)) or QGuiApplication.primaryScreen()
        area = screen.availableGeometry()
        x = max(area.left(), min(spot.x(), area.right() + 1 - self.width()))
        y = max(area.top(), min(spot.y(), area.bottom() + 1 - self.height()))
        self.move(x, y)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self._drag = event.globalPosition().toPoint() - self.pos()
            self._moved = False
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._drag is not None and event.buttons() & Qt.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag)
            self._moved = True
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if self._drag is not None and event.button() == Qt.LeftButton:
            self._drag = None
            if not self._moved:                                   # a plain click: nothing to remember
                event.accept()
                return
            self._spot = self.pos()
            self._place()                                         # dropped half off-screen: pull it back
            self._spot = self.pos()
            self.settings.setValue("window/pos", f"{self._spot.x()},{self._spot.y()}")
            self.settings.sync()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:                       # back to the middle, and forget the spot
            self._drag = None
            self.settings.remove("window/pos")
            self.settings.sync()
            self._spot = None
            self._place()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def summon(self) -> None:
        self._spot = self.saved_spot()
        self._place()
        self.show()
        self.raise_()
        self.activateWindow()
        if sys.platform == "win32":
            ctypes.windll.user32.SetForegroundWindow(ctypes.c_void_p(int(self.winId())))
        self.input.setFocus()
        self.input.selectAll()

    def toggle(self) -> None:
        if self.isVisible() and self.isActiveWindow():
            self.hide()
        else:
            self.summon()

    def nativeEvent(self, event_type, message):
        if sys.platform == "win32" and bytes(event_type) == b"windows_generic_MSG":
            from ctypes import wintypes

            msg = wintypes.MSG.from_address(int(message))
            if msg.message == WM_HOTKEY and msg.wParam == HOTKEY_ID:
                self.toggle()
                return True, 0
        return super().nativeEvent(event_type, message)

    def changeEvent(self, event) -> None:
        if event.type() == QEvent.ActivationChange and not self.isActiveWindow() and self.isVisible():
            QTimer.singleShot(150, self._hide_if_inactive)       # clicked elsewhere: get out of the way
        super().changeEvent(event)

    def _hide_if_inactive(self) -> None:
        if not self._dialog and not self.isActiveWindow() and not QApplication.activePopupWidget():
            self.hide()

    # -- keys ----------------------------------------------------------------------
    def eventFilter(self, obj, event) -> bool:
        if event.type() != QEvent.KeyPress:
            return False
        key, mods = event.key(), event.modifiers()
        if key == Qt.Key_Escape:
            if self.listener.busy:
                self.listener.cancel()
            elif self._pending is not None and self._pending_scope not in (None, "back"):
                self.engine.cancel()                              # stop reading files
            elif self.scopes:
                self.pop_scope()
            else:
                self.hide()
            return True
        if key == Qt.Key_F and mods & Qt.ControlModifier:
            self.look_inside()
            return True
        if key == Qt.Key_O and mods & Qt.ControlModifier:
            self.choose_folder()
            return True
        if (obj is self.input and key == Qt.Key_Backspace and not self.input.text() and self.scopes
                and not self.input.hasSelectedText()):
            self.pop_scope()
            return True
        if key == Qt.Key_M and mods & Qt.ControlModifier:
            self.listen()
            return True
        if key in (Qt.Key_Return, Qt.Key_Enter) and mods & Qt.ControlModifier:
            self.act("reveal")
            return True
        if key == Qt.Key_S and mods & Qt.ControlModifier:
            self.act("similar")
            return True
        if obj is self.input and key in (Qt.Key_Down, Qt.Key_Up):
            self._step(1 if key == Qt.Key_Down else -1)
            return True
        if obj is self.list and event.text().isprintable() and event.text() and not mods & Qt.ControlModifier:
            self.input.setFocus()                                 # typing while the list has focus
            self.input.keyPressEvent(event)
            return True
        return False

    def _step(self, delta: int) -> None:
        rows = [i for i in range(self.list.count()) if self.list.item(i).data(Qt.UserRole)]
        if not rows:
            return
        current = self.list.currentRow()
        later = [r for r in rows if (r > current if delta > 0 else r < current)]
        target = (later[0] if delta > 0 else later[-1]) if later else current
        if target in rows:
            self.list.setCurrentRow(target)

    # -- asking ----------------------------------------------------------------------
    def _enter(self) -> None:
        text = self.input.text().strip()
        if not text:
            return
        if text == self._last_text and self.selected():
            self.act("open")                                      # Enter again opens the highlighted file
            return
        self.search(text)

    def search(self, text: str) -> None:
        self._last_text = text
        self._hide_after = False
        top = self.scopes[-1] if self.scopes else None
        if text.lower().strip(" .!") in ("back", "go back", "undo") and self.scopes:
            self.pop_scope()
            return
        if top and top["kind"] in ("inside", "files") and not _COMMAND_RE.fullmatch(text.strip(" .!?")):
            from .session import inside_phrase

            phrase = inside_phrase(text) or text
            self.set_status(f"Looking inside for '{phrase}'...  (Esc to stop)")
            self._pending_scope = top
            paths = top["value"] if top["kind"] == "files" else None
            self._pending = self.engine.inside(phrase, paths, again=top["done"])
            return
        self.set_status("Searching...")
        self._pending_scope = None
        folder = next((sc["value"] for sc in reversed(self.scopes) if sc["kind"] == "folder"), None)
        self._pending = self.engine.ask(text, folder=folder)

    def selected(self) -> int | None:
        item = self.list.currentItem()
        return item.data(Qt.UserRole) if item else None

    def act(self, action: str) -> None:
        n = self.selected()
        if not n:
            return
        self._pending_scope = None
        command = {"open": f"open {n}", "reveal": f"show {n} in folder", "similar": f"similar to {n}"}[action]
        self._hide_after = action in ("open", "reveal")
        if action == "similar":
            self.input.setText(f"similar to {n}")
            self._last_text = self.input.text()
            self.set_status("Looking for copies and versions...")
        self._pending = self.engine.ask(command)

    def _menu(self, pos) -> None:
        if not self.selected():
            return
        menu = QMenu(self)
        for label, action in (("Open\tEnter", "open"), ("Show in folder\tCtrl+Enter", "reveal"),
                              ("Find similar copies\tCtrl+S", "similar")):
            menu.addAction(label, lambda a=action: self.act(a))
        item = self.list.currentItem()
        menu.addAction("Copy path", lambda: QGuiApplication.clipboard().setText(item.data(Qt.UserRole + 1)))
        menu.exec(self.list.mapToGlobal(pos))

    # -- showing answers --------------------------------------------------------------
    def set_status(self, text: str) -> None:
        keys = ["Enter open", "Ctrl+Enter show in folder", "Ctrl+S similar"]
        can_look = hasattr(self, "look_btn") and not self.look_btn.isHidden()
        keys += ["Ctrl+F look inside"] if can_look else ["Ctrl+O folder"]
        keys += ["Ctrl+M speak", "Esc back" if self.scopes else "Esc close"]
        self.footer.setText(" &nbsp;·&nbsp; ".join([html.escape(text)] + keys))

    # -- speaking ---------------------------------------------------------------------
    def listen(self) -> None:
        """The mic button / Ctrl+M: start listening, or finish if already listening."""
        self.listener.toggle()

    def _voice_state(self, state: str) -> None:
        self.voice_state = state
        listening = state == "listening"
        self.mic.setIcon(mic_icon("#e5484d" if listening else self.colors["dim"]))
        self.input.setPlaceholderText("Listening... speak now" if listening
                                      else "Ask for a file, e.g. last lab manual I saved in nov")
        if listening:
            self.input.clear()
            self.set_status("Listening: pause when you're done, or click the mic")
            self._voice_note = True
        elif state == "thinking":
            self.set_status("Writing down what you said...")
            self._voice_note = True
        elif self._voice_note:                                    # but leave "Searching..." alone
            self.set_status(self._base)
            self._voice_note = False

    def _voice_heard(self, text: str) -> None:
        self._voice_note = False
        self.input.setText(text)
        self.search(text)

    def _voice_failed(self, message: str) -> None:
        self.list.clear()
        self.list.hide()
        self.info.setText(html.escape(message, quote=False))
        self.info.show()
        self._fit()

    def hideEvent(self, event) -> None:
        self.listener.cancel()                                    # never keep listening out of sight
        super().hideEvent(event)

    def _set_base(self, text: str) -> None:
        self._base = text                                         # e.g. "62,545 files indexed"
        self.set_status(text)

    def _show_reply(self, request: int, reply) -> None:
        if request != self._pending:                              # an older search finished late
            return
        self._pending = None
        scope, self._pending_scope = self._pending_scope, None
        self.set_status(self._base)
        if isinstance(reply, Exception):
            self._message(f"Something went wrong: {reply}")
            return
        if reply.kind == "inside":
            if isinstance(scope, dict) and scope in self.scopes:
                scope["done"] = True                              # the answer to this tag
            elif scope != "back":                                 # "the one that mentions ..." typed: a new tag
                self.scopes.append({"kind": "inside", "value": None, "label": "", "done": True})
            top = self.scopes[-1]
            if top["kind"] == "inside":
                top["label"] = f"Inside {reply.inside.looked} file{'s' if reply.inside.looked != 1 else ''}"
            self._render_scopes()
        self._shown = reply.kind if reply.kind != "message" else self._shown
        if reply.kind == "results":
            self._results(reply)
        elif reply.kind == "similar":
            self._similar(reply)
        elif reply.kind == "inside":
            self._inside(reply)
        elif reply.kind == "message":
            if self._hide_after and not reply.text.startswith(("File no longer", "Could not", "There is no")):
                self.hide()
                return
            self._message(reply.text)
        self._fit()

    def _message(self, text: str) -> None:
        self.list.clear()
        self.list.hide()
        self._shown = None
        self._update_actions()
        self.info.setText(f"<pre style='font-family: Consolas, monospace; font-size: 12px;'>{html.escape(text)}</pre>")
        self.info.show()
        self._fit()

    def _results(self, reply) -> None:
        pq, out = reply.query, reply.outcome
        if not reply.offset:
            self.list.clear()
        understood = pq.describe().replace(" [rules]", "").replace(" [llm]", "")
        lines = [f"Understood: {html.escape(understood)}"] + [f"note: {html.escape(n)}" for n in pq.notes]
        results = out.results or out.outside
        if not results:
            lines.append(f"<b>No files match.</b> {out.total:,} files indexed." if out.total else "<b>No files match.</b>")
        elif out.outside and not out.results:
            lines.append("<b>Nothing saved at that time.</b> Closest match saved at another time:")
        elif out.weak:
            lines.append("No strong match. Closest files:")
        self.info.setText("<br>".join(lines))
        self.info.show()
        for n, r in enumerate(results, start=reply.offset + 1):
            stamp = (f"added {_when(r.arrived)}" if pq.time_field == "arrived" and r.arrived
                     else f"saved {_when(r.modified)}")
            extra = []
            if r.copies:
                extra.append(f"+{len(r.copies)} exact cop{'y' if len(r.copies) == 1 else 'ies'}")
            if r.more_in_folder:
                extra.append(f"+{r.more_in_folder} more in this folder")
            if r.status in NOTES:
                extra.append(NOTES[r.status])
            self._add(n, r, f"{stamp} · {_size(r.size)}", r.snippet or "", extra)
        self._select_first()

    def _similar(self, reply) -> None:
        s = reply.similar
        self.list.clear()
        self.info.setText(f"Similar to: <b>{html.escape(s.target.name)}</b> &nbsp;"
                          f"<span>{html.escape(pretty(str(Path(s.target.path).parent)))}</span>")
        self.info.show()
        if not s.groups:
            self.info.setText(self.info.text() + "<br><b>No similar files found.</b>")
        n = 0
        for group, items in s.groups.items():
            header = QListWidgetItem(f"{group}  ({len(items)})")
            header.setFlags(Qt.NoItemFlags)
            font = header.font()
            font.setBold(True)
            header.setFont(font)
            header.setForeground(QColor(self.colors["accent"]))
            self.list.addItem(header)
            for r in items:
                n += 1
                self._add(n, r, f"{(r.similarity or 0) * 100:.0f}% similar · saved {_when(r.modified)}", "", [])
        self._select_first()

    def _elide(self, text: str, px: int = 12, mode=Qt.ElideRight, italic: bool = False) -> str:
        """Shorten to the row width with '…' (rich-text labels don't do it themselves)."""
        font = QFont(self.font())
        font.setPixelSize(px)
        font.setItalic(italic)
        return QFontMetrics(font).elidedText(" ".join(text.split()), mode, self.ROW_TEXT_PX)

    ROW_TEXT_PX = 690

    def _add(self, n: int, r, meta: str, snippet: str, extra: list[str], snippet_html: str = "") -> None:
        c = self.colors
        folder = self._elide(pretty(str(Path(r.path).parent)), mode=Qt.ElideMiddle)
        body = (f"<div style='color:{c['text']}; font-size: 14px;'><b>{html.escape(r.name)}</b>"
                f" <span style='color:{c['dim']}; font-size: 12px;'>&nbsp;{html.escape(meta)}</span></div>"
                f"<div style='color:{c['dim']}; font-size: 12px;'>{html.escape(folder)}</div>")
        if snippet:
            snippet = self._elide(snippet, italic=True)
            body += f"<div style='color:{c['dim']}; font-size: 12px;'><i>{html.escape(snippet)}</i></div>"
        if snippet_html:                                          # found words in bold; may take two lines
            bold = f"<b style='color:{c['accent']}'>"
            body += f"<div style='color:{c['text']}; font-size: 12px;'>{snippet_html.replace('<b>', bold)}</div>"
        if extra:
            body += f"<div style='color:{c['accent']}; font-size: 11px;'>{html.escape(' · '.join(extra))}</div>"
        label = QLabel(body)
        label.setTextFormat(Qt.RichText)
        label.setContentsMargins(8, 5, 8, 5)
        label.setAttribute(Qt.WA_TransparentForMouseEvents)
        if snippet_html:
            label.setWordWrap(True)
            label.setFixedWidth(self.ROW_TEXT_PX + 30)
        item = QListWidgetItem()
        item.setData(Qt.UserRole, n)
        item.setData(Qt.UserRole + 1, r.path)
        item.setToolTip(r.path)
        width = self.ROW_TEXT_PX + 30
        item.setSizeHint(QSize(width, label.heightForWidth(width)) if snippet_html else label.sizeHint())
        self.list.addItem(item)
        self.list.setItemWidget(item, label)

    def _inside(self, reply) -> None:
        out, items = reply.inside, reply.items or []
        self.list.clear()
        took = f"{out.seconds:.1f} s" + (f", {out.read} read now" if out.read else "")
        lines = [f"Looked inside {out.looked} file{'s' if out.looked != 1 else ''} for "
                 f"<b>{html.escape(out.phrase)}</b> ({took})"]
        if not out.hits:
            lines.append("<b>No page mentions it.</b>" + (" Some pages are handwritten and not read yet."
                                                          if out.handwriting else ""))
        elif out.meaning_only:
            lines.append("No page has those words. <b>Closest in meaning:</b>")
        if out.skipped:
            why = "; ".join(f"{html.escape(Path(p).name)}: {html.escape(w)}" for p, w in out.skipped[:3])
            lines.append(f"Skipped {len(out.skipped)}: {why}" + (" ..." if len(out.skipped) > 3 else ""))
        self.info.setText("<br>".join(lines))
        self.info.show()
        for n, (hit, r) in enumerate(zip(out.hits, items), start=1):
            more = f" · {hit.pages} pages match" if hit.pages > 1 else ""
            self._add(n, r, f"{hit.page} · {KINDS[hit.kind]}{more}", "", [], snippet_html=hit.snippet)
        self._handwriting_files = len(out.handwriting)
        self._select_first()

    def _update_actions(self) -> None:
        has_files = self._shown in ("results", "similar", "inside") and any(
            self.list.item(i).data(Qt.UserRole) for i in range(self.list.count()))
        self.look_btn.setVisible(has_files)
        hand = self._shown == "inside" and self._handwriting_files > 0
        self.hand_btn.setVisible(hand)
        if hand:
            n = self._handwriting_files
            self.hand_btn.setText(f"Also read handwriting in {n} file{'s' if n != 1 else ''} (slow)")
        self.actions.setVisible(has_files or hand)
        if hasattr(self, "_base") and self._pending is None:
            self.set_status(self._base)

    def _select_first(self) -> None:
        self.list.setVisible(self.list.count() > 0)
        self._update_actions()
        for i in range(self.list.count()):
            if self.list.item(i).data(Qt.UserRole):
                self.list.setCurrentRow(i)
                break

    # -- where to look: tags, the + button, dropping files -----------------------------------
    def _render_scopes(self) -> None:
        while self.tags.count():
            w = self.tags.takeAt(0).widget()
            if w:
                w.hide()                                          # gone now, not at the next event loop
                w.setParent(None)
                w.deleteLater()
        for sc in self.scopes:
            label = sc["label"] or {"inside": "Inside these files", "files": "Files"}.get(sc["kind"], "Folder")
            tag = QPushButton(f"{label}  ✕", objectName="scope")
            tag.setCursor(Qt.PointingHandCursor)
            tag.setToolTip(sc["value"] if sc["kind"] == "folder" else
                           "\n".join(sc["value"][:10]) if sc["kind"] == "files" else
                           "Looking inside the files found before. Click (or Esc) to go back.")
            tag.clicked.connect(lambda _=False, sc=sc: self.pop_scope(sc))
            self.tags.addWidget(tag)
        top = self.scopes[-1] if self.scopes else None
        hints = {"folder": f"Search in {top['label']}..." if top else "",
                 "files": "Words to find inside these files, e.g. ER diagram",
                 "inside": "Words to find inside these files, e.g. ER diagram"}
        self.input.setPlaceholderText(hints[top["kind"]] if top else
                                      "Ask for a file, e.g. last lab manual I saved in nov")
        self._update_actions()

    def _clear_answer(self) -> None:
        self.list.clear()
        self.list.hide()
        self.info.hide()
        self._shown = None
        self._update_actions()
        self._fit()

    def push_scope(self, kind: str, value, label: str) -> None:
        self.scopes.append({"kind": kind, "value": value, "label": label, "done": False})
        self.input.clear()
        self._render_scopes()
        self.input.setFocus()

    def pop_scope(self, which: dict | None = None) -> None:
        """Remove the last tag (or `which` and the ones after it), going back a step each time."""
        if not self.scopes:
            return
        stop = self.scopes.index(which) if which in self.scopes else len(self.scopes) - 1
        undo = 0
        while len(self.scopes) > stop:
            sc = self.scopes.pop()
            undo += sc["kind"] in ("inside", "files") and sc["done"]
        for _ in range(undo):                                     # the session steps back as often
            self._pending_scope = "back"
            self._pending = self.engine.back()
        self._render_scopes()
        self.input.setFocus()

    def look_inside(self) -> None:
        """Ctrl+F / the Look inside button: the next words are looked for inside the files on show."""
        if not any(self.list.item(i).data(Qt.UserRole) for i in range(self.list.count())):
            self.set_status("Search for something first, then look inside what it found (Ctrl+F)")
            return
        self.push_scope("inside", None, "Inside these files")

    def read_handwriting(self) -> None:
        self.set_status("Reading handwriting with the local vision model (about 20 s a page; Esc to stop)...")
        self._pending_scope = self.scopes[-1] if self.scopes else "back"
        self._pending = self.engine.with_handwriting()

    def _reading(self, text: str) -> None:
        if self._pending is not None:
            self.set_status(f"{text}  (Esc to stop)")

    def recent_folders(self) -> list[str]:
        raw = self.settings.value("scope/recent", [])
        folders = [raw] if isinstance(raw, str) else list(raw or [])
        return [f for f in folders if f and os.path.isdir(f)]

    def _fill_plus_menu(self) -> None:
        menu = self.plus_menu
        menu.clear()
        menu.addAction("Search in a folder...\tCtrl+O", self.choose_folder)
        menu.addAction("Look inside files...", self.choose_files)
        recent = self.recent_folders()
        if recent:
            menu.addSeparator()
            for folder in recent[:5]:
                menu.addAction(pretty(folder), lambda f=folder: self.set_folder(f))
        menu.addSeparator()
        menu.addAction("Add folders to deskfind...", self.add_folders.emit)

    def _dialog_open(self, run):
        self._dialog = True
        try:
            return run()
        finally:
            self._dialog = False
            self.summon_keep()

    def summon_keep(self) -> None:
        """Back in front after a dialog, without moving or clearing anything."""
        self.show()
        self.raise_()
        self.activateWindow()
        self.input.setFocus()

    def choose_folder(self) -> None:
        start = (self.recent_folders() or [str(Path.home())])[0]
        folder = self._dialog_open(lambda: QFileDialog.getExistingDirectory(self, "Search in a folder", start))
        if folder:
            self.set_folder(folder)

    def choose_files(self) -> None:
        start = (self.recent_folders() or [str(Path.home())])[0]
        files, _ = self._dialog_open(lambda: QFileDialog.getOpenFileNames(self, "Look inside files", start))
        if files:
            self.set_files(files)

    def set_folder(self, folder: str) -> None:
        folder = str(Path(folder).resolve())
        recent = [folder] + [f for f in self.recent_folders() if f.lower() != folder.lower()]
        self.settings.setValue("scope/recent", recent[:5])
        self.settings.sync()
        self.scopes = []                                          # a new place: start over
        self._clear_answer()
        name = Path(folder).name or folder
        self.push_scope("folder", folder, name)
        if not folder_indexed(self.engine.db_path, folder):
            self.set_status(f"Reading {name} first (it stays in deskfind); you can search as it goes")
            self.index_folder.emit(folder)

    def set_files(self, files: list[str]) -> None:
        files = [str(Path(f).resolve()) for f in files]
        label = Path(files[0]).name if len(files) == 1 else f"{len(files)} files"
        if len(label) > 28:
            label = label[:25] + "..."
        self.scopes = []
        self._clear_answer()
        self.push_scope("files", files, label)
        self.set_status("Type the words to find inside, then Enter")

    def dragEnterEvent(self, event) -> None:
        if event.mimeData().hasUrls() and any(u.isLocalFile() for u in event.mimeData().urls()):
            event.acceptProposedAction()

    def dropEvent(self, event) -> None:
        paths = [u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile()]
        folders = [p for p in paths if os.path.isdir(p)]
        if len(paths) == 1 and folders:
            self.set_folder(folders[0])                            # one folder: search in it
        else:                                                     # files (and folders' files): look inside
            files = [p for p in paths if os.path.isfile(p)] + [f for d in folders for f in files_in(d)]
            if files:
                self.set_files(files)
        event.acceptProposedAction()

    def _fit(self) -> None:
        rows = sum(self.list.sizeHintForRow(i) if self.list.itemWidget(self.list.item(i)) is None
                   else self.list.item(i).sizeHint().height() for i in range(self.list.count()))
        self.list.setFixedHeight(min(rows + 6, 460) if self.list.count() else 0)
        for layout in (self._box, self.layout()):                 # recompute, or the old minimum height sticks
            layout.invalidate()
            layout.activate()
        layout = self.layout()                                    # wrapped labels: height for this width
        self.resize(760, layout.heightForWidth(760) if layout.hasHeightForWidth() else self.sizeHint().height())
        if self.isVisible():
            self._place()                                         # taller now: may need to move up


# --- first run: what to index --------------------------------------------------------------------
class SetupDialog(QDialog):
    """Asks what deskfind should search, once, when there is no index yet (or from the tray menu)."""

    def __init__(self, first_run: bool = True, autostart: bool = True, parent=None):
        super().__init__(parent, Qt.WindowStaysOnTopHint)
        from .places import fixed_drives, known_folders

        self.setWindowTitle("Set up deskfind" if first_run else "Add folders to deskfind")
        self.setWindowIcon(make_icon(tile=True))
        self.setMinimumWidth(500)
        known = known_folders()
        self.home = [known[k] for k in ("desktop", "documents", "downloads") if k in known]
        drives = fixed_drives()
        box = QVBoxLayout(self)
        intro = QLabel("<b>What should deskfind search?</b><br>Everything stays on this PC: files are read here "
                       "and nothing is uploaded." if first_run else "<b>Which folders should deskfind add?</b>")
        intro.setWordWrap(True)
        box.addWidget(intro)
        self.choice = QButtonGroup(self)
        self.home_btn = QRadioButton("Desktop, Documents and Downloads (usually a few minutes)")
        self.pc_btn = QRadioButton(f"The whole PC: {', '.join(d.rstrip(chr(92)) for d in drives)} "
                                   "(the first time can take an hour or more)")
        self.pick_btn = QRadioButton("Folders I choose:")
        for i, b in enumerate((self.home_btn, self.pc_btn, self.pick_btn)):
            self.choice.addButton(b, i)
            box.addWidget(b)
        self.folders = QListWidget()
        self.folders.setMaximumHeight(90)
        add = QPushButton("Add a folder...")
        add.clicked.connect(self._add_folder)
        row = QHBoxLayout()
        row.setContentsMargins(24, 0, 0, 0)
        row.addWidget(self.folders, 1)
        row.addWidget(add, 0, Qt.AlignTop)
        box.addLayout(row)
        (self.home_btn if first_run else self.pick_btn).setChecked(True)
        self.start_at_login = QCheckBox("Start deskfind when I sign in to Windows")
        self.start_at_login.setChecked(autostart)
        self.start_at_login.setVisible(first_run)
        box.addWidget(self.start_at_login)
        note = QLabel("You can keep working while it reads your files. Scanned PDFs and handwritten notes are "
                      "read later, while the PC is idle.")
        note.setWordWrap(True)
        note.setStyleSheet("color: gray;")
        box.addWidget(note)
        buttons = QDialogButtonBox()
        buttons.addButton("Start", QDialogButtonBox.AcceptRole)
        buttons.addButton("Not now", QDialogButtonBox.RejectRole)
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        box.addWidget(buttons)

    def _add_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "Choose a folder for deskfind to search")
        if folder:
            self.folders.addItem(str(Path(folder)))
            self.pick_btn.setChecked(True)

    def _accept(self) -> None:
        if self.pick_btn.isChecked() and not self.folders.count():
            self._add_folder()
            if not self.folders.count():
                return
        self.accept()

    def index_args(self) -> list[str]:
        """Arguments for `deskfind index`."""
        if self.pc_btn.isChecked():
            return ["--pc"]
        if self.pick_btn.isChecked():
            return [self.folders.item(i).text() for i in range(self.folders.count())]
        return list(self.home)


class IndexJob(QObject):
    """Runs `deskfind index ...` in a hidden console process and reports its progress."""

    progress = Signal(int)                # files looked at so far
    done = Signal(bool, str)              # ok, last lines of output

    def __init__(self, db_path: Path, args: list[str]):
        super().__init__()
        self.argv = config.cli_argv("--db", str(db_path), "index", *args)
        self.proc: subprocess.Popen | None = None

    def start(self) -> None:
        threading.Thread(target=self._run, name="deskfind-index", daemon=True).start()

    def _run(self) -> None:
        env = dict(os.environ, PYTHONIOENCODING="utf-8", DESKFIND_DOWNLOAD="1")
        if not config.FROZEN:
            env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(Path(__file__).resolve().parents[1]),
                                                              env.get("PYTHONPATH")]))
        flags = 0x08000000 | 0x00004000 if sys.platform == "win32" else 0   # no window, below-normal priority
        tail: collections.deque[str] = collections.deque(maxlen=12)
        log.info("indexing: %s", " ".join(self.argv[1:]))
        try:
            self.proc = subprocess.Popen(self.argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                         stderr=subprocess.STDOUT, env=env, creationflags=flags)
            buf = b""
            while chunk := self.proc.stdout.read1(4096):
                buf += chunk
                *lines, buf = re.split(rb"[\r\n]", buf)
                for raw in lines:
                    line = raw.decode("utf-8", "replace").strip()
                    if not line:
                        continue
                    m = re.match(r"files ([\d,]+) \|", line)
                    if m:
                        self.progress.emit(int(m.group(1).replace(",", "")))
                    tail.append(line)
            ok = self.proc.wait() == 0
        except OSError as err:
            ok, tail = False, collections.deque([str(err)])
        for line in tail:
            log.info("index: %s", line)
        self.done.emit(ok, "\n".join(tail))

    def cancel(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()


# --- the tray icon -----------------------------------------------------------------------------
def icon_pixmap(size: int = 64, tile: bool = False) -> QPixmap:
    """A magnifying glass, painted (no image files). tile=True: white on a blue rounded square."""
    pix = QPixmap(size, size)
    pix.fill(Qt.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.Antialiasing)
    k = size / 64
    if tile:
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#0a64c8"))
        p.drawRoundedRect(0, 0, size, size, 14 * k, 14 * k)
        p.setPen(QPen(QColor("white"), 6.5 * k, Qt.SolidLine, Qt.RoundCap))
        p.setBrush(Qt.NoBrush)
        p.drawEllipse(14 * k, 12 * k, 26 * k, 26 * k)
        p.drawLine(36 * k, 35 * k, 50 * k, 49 * k)
    else:
        p.setPen(QPen(QColor("#0a64c8"), 8 * k, Qt.SolidLine, Qt.RoundCap))
        p.drawEllipse(8 * k, 8 * k, 34 * k, 34 * k)
        p.drawLine(38 * k, 38 * k, 56 * k, 56 * k)
    p.end()
    return pix


def make_icon(tile: bool = False) -> QIcon:
    icon = QIcon()
    for size in (16, 20, 24, 32, 48, 64, 128):
        icon.addPixmap(icon_pixmap(size, tile))
    return icon


def is_tray_command(command: str | None) -> bool:
    """Does a start-at-login command start the tray app (source or installed form)?"""
    return bool(command) and bool(re.search(r"'tray'|\stray\s", command))


class TrayApp(QObject):
    watching = Signal(str)                # menu text, set from the watcher thread

    def __init__(self, app: QApplication, db_path: Path, hotkey: str, background: bool, delay: float):
        super().__init__()
        self.job: IndexJob | None = None
        self.app, self.db_path, self.background = app, Path(db_path), background
        self.engine = Engine(self.db_path)
        self.listener = Listener(self._setting("voice_language") or "en")
        self.window = SearchWindow(self.engine, listener=self.listener)
        self.window.add_folders.connect(lambda: self.setup(first_run=False))
        self.window.index_folder.connect(self._read_folder)
        self._queued: list[str] = []
        self.watcher = None
        self.tray = QSystemTrayIcon(make_icon(), self.app)
        self.hotkey = self._claim_hotkey(hotkey)
        self.window.hotkey = self.hotkey
        self.tray.setToolTip(f"deskfind: press {hotkey_label(self.hotkey)} to search" if self.hotkey
                             else "deskfind: click to search")
        self.tray.activated.connect(self._clicked)
        self.tray.setContextMenu(self._build_menu())
        self.tray.show()
        self._idle = QTimer(self, interval=60_000, timeout=self._release_if_idle)
        self._idle.start()
        QTimer.singleShot(int(delay * 1000), self._start_work)    # at login: let Windows settle first

    def _setting(self, key: str) -> str | None:
        db = dbm.connect(self.db_path)
        try:
            return dbm.get_meta(db, key)
        finally:
            db.close()

    def _release_if_idle(self) -> None:
        self.engine.release_model_if_idle()
        self.listener.release_if_idle()

    def _claim_hotkey(self, wanted: str) -> str | None:
        hwnd = int(self.window.winId())
        for candidate in dict.fromkeys([wanted, FALLBACK_HOTKEY]):
            try:
                if register_hotkey(hwnd, candidate):
                    if candidate != wanted:
                        self.tray.showMessage("deskfind", f"{hotkey_label(wanted)} is taken by another app; "
                                              f"using {hotkey_label(candidate)} instead.")
                    log.info("search shortcut: %s", candidate)
                    return candidate
            except ValueError as err:
                log.warning("%s", err)
        log.warning("no global shortcut could be registered; use the tray icon")
        return None

    def _build_menu(self) -> QMenu:
        menu = QMenu()
        label = f"Search\t{hotkey_label(self.hotkey)}" if self.hotkey else "Search"
        menu.addAction(label, self.window.summon)
        menu.addAction("Recent changes", self._recent)
        menu.addAction("Add folders...", lambda: self.setup(first_run=False))
        menu.addSeparator()
        self.watch_state = menu.addAction("Watching: starting...")
        self.watch_state.setEnabled(False)
        self.watching.connect(self.watch_state.setText)
        self.autostart = QAction("Start with Windows", menu, checkable=True)
        self.autostart.setChecked(self._autostart_is_tray())
        self.autostart.toggled.connect(self._set_autostart)
        menu.addAction(self.autostart)
        menu.addAction("Open log", lambda: os.startfile(self.db_path.with_name("watch.log"))
                       if sys.platform == "win32" else None)
        menu.addSeparator()
        menu.addAction("Quit", self.quit)
        return menu

    def _clicked(self, reason) -> None:
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            self.window.toggle()

    def _recent(self) -> None:
        self.window.summon()
        self.window.input.setText("recent changes")
        self.window.search("recent changes")

    # -- background work ---------------------------------------------------------------
    def _roots(self) -> list[str]:
        db = dbm.connect(self.db_path)
        try:
            return dbm.roots(db)
        finally:
            db.close()

    def _start_work(self) -> None:
        self.engine.start()
        if not self._roots():
            self.watch_state.setText("Watching: nothing yet")
            if self.background:
                self.tray.showMessage("deskfind", "Click here to choose what deskfind should search.")
                self.tray.messageClicked.connect(self.setup)
            else:
                QTimer.singleShot(300, self.setup)
            return
        self._watch()

    def _watch(self) -> None:
        """(Re)start the watcher so it covers every indexed folder."""
        from .watch import InstanceLock, Watcher

        old, self.watcher = self.watcher, None

        def run():
            if old:
                old.stop()
            pid = InstanceLock(self.db_path).holder_pid()
            if pid:
                self.watching.emit(f"Watching: done by another deskfind (pid {pid})")
                return
            watcher = Watcher(self.db_path, background=True)
            watcher.start()
            self.watcher = watcher
            self.watching.emit("Watching: " + ", ".join(self._roots()))

        threading.Thread(target=run, name="deskfind-watch-start", daemon=True).start()

    # -- choosing what to index ---------------------------------------------------------
    def setup(self, first_run: bool | None = None) -> None:
        if self.job:
            self.tray.showMessage("deskfind", "Still reading your files; you can search what is done so far.")
            return
        if first_run is None:
            first_run = not self._roots()
        dialog = SetupDialog(first_run=first_run)
        dialog.activateWindow()
        if dialog.exec() != QDialog.Accepted:
            return
        if first_run and sys.platform == "win32":
            self.autostart.setChecked(dialog.start_at_login.isChecked())
        self.index(dialog.index_args())

    def _read_folder(self, folder: str) -> None:
        """A folder chosen in the search box that is not indexed yet: read it, and keep it."""
        if self.job:
            self._queued.append(folder)
            return
        self.index([folder])

    def index(self, args: list[str]) -> None:
        self.job = IndexJob(self.db_path, args)
        self.job.progress.connect(self._indexing)
        self.job.done.connect(self._indexed)
        self.watch_state.setText("Reading your files...")
        self.tray.showMessage("deskfind", "Reading your files in the background. You can already search "
                              f"with {hotkey_label(self.hotkey) if self.hotkey else 'the tray icon'}; "
                              "results fill in as it goes.")
        self.job.start()

    def _indexing(self, files: int) -> None:
        text = f"Reading your files: {files:,} so far"
        self.watch_state.setText(text)
        self.tray.setToolTip(f"deskfind: {text.lower()}")
        self.window._set_base(text)

    def _indexed(self, ok: bool, output: str) -> None:
        self.job = None
        self.tray.setToolTip(f"deskfind: press {hotkey_label(self.hotkey)} to search" if self.hotkey
                             else "deskfind: click to search")
        if not ok:
            self.watch_state.setText("Reading files failed (see Open log)")
            self.tray.showMessage("deskfind", "Reading your files stopped with an error. "
                                  "Open the log from the tray menu for details.", QSystemTrayIcon.Warning)
            return
        db = dbm.connect(self.db_path)
        total = db.execute("SELECT COUNT(*) FROM files").fetchone()[0]
        db.close()
        self.window._set_base(f"{total:,} files indexed")
        if self._queued:
            folders, self._queued = list(dict.fromkeys(self._queued)), []
            self.index(folders)
            return
        self.tray.showMessage("deskfind is ready", f"{total:,} files can be searched. Press "
                              f"{hotkey_label(self.hotkey) if self.hotkey else 'the tray icon'} to search.")
        self._watch()

    # -- start with Windows ------------------------------------------------------------
    def _autostart_is_tray(self) -> bool:
        if sys.platform != "win32":
            return False
        from .watch import autostart_get

        return is_tray_command(autostart_get())

    def _set_autostart(self, on: bool) -> None:
        from .watch import autostart_command, autostart_remove, autostart_set

        if on:
            autostart_set(autostart_command(self.db_path, "tray"))
        else:
            autostart_remove()

    def quit(self) -> None:
        self.tray.hide()
        self.window.hide()
        self.engine.shutdown()
        if self.job:
            self.job.cancel()
        if self.watcher:
            threading.Thread(target=self.watcher.stop, daemon=True).start()
            QTimer.singleShot(3000, self.app.quit)                # give it a moment to close the worker
        else:
            self.app.quit()


# --- one instance per index --------------------------------------------------------------------
def _server_name(db_path: Path) -> str:
    import hashlib

    return "deskfind-" + hashlib.sha1(str(Path(db_path).resolve()).lower().encode()).hexdigest()[:12]


def tell_running(db_path: Path, message: bytes) -> bool:
    """Send 'show' or 'quit' to the app already running for this index. False if none is."""
    probe = QLocalSocket()
    probe.connectToServer(_server_name(db_path))
    if not probe.waitForConnected(300):
        return False
    probe.write(message)
    probe.waitForBytesWritten(300)
    probe.disconnectFromServer()
    return True


def run_tray(db_path: Path, hotkey: str | None = None, background: bool = False, delay: float = 0.0,
             quit_running: bool = False) -> int:
    app = QApplication.instance() or QApplication(sys.argv[:1])
    app.setQuitOnLastWindowClosed(False)
    app.setApplicationName("deskfind")
    name = _server_name(db_path)
    if quit_running:                                              # used by the uninstaller and updates
        return 0 if tell_running(db_path, b"quit") else 1
    if tell_running(db_path, b"show"):                            # already running: show that one
        return 0
    QLocalServer.removeServer(name)                               # a stale name from a crash
    server = QLocalServer()
    server.listen(name)
    if not QSystemTrayIcon.isSystemTrayAvailable():
        log.warning("no system tray available")
    if hotkey is None:
        db = dbm.connect(db_path)
        hotkey = dbm.get_meta(db, "tray_hotkey") or DEFAULT_HOTKEY
        db.close()
    tray = TrayApp(app, db_path, hotkey, background, delay)

    def on_connection():
        sock = server.nextPendingConnection()
        sock.waitForReadyRead(300)
        message = bytes(sock.readAll())
        sock.disconnectFromServer()
        if message == b"show":
            tray.window.summon()
        elif message == b"quit":
            log.info("asked to quit")
            tray.quit()

    server.newConnection.connect(on_connection)
    if not background:
        QTimer.singleShot(0, tray.window.summon)
    log.info("tray started (pid %s)", os.getpid())
    return app.exec()
