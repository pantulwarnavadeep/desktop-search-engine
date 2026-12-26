# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Navadeep Pantulwar
"""Command line: index folders, ask questions, chat."""
from __future__ import annotations

import argparse
import json
import re
import os
import sys
from datetime import datetime
from pathlib import Path

from . import NO_CONSOLE, config, db as dbm
from .db import norm
from .indexer import _under, index_roots
from .places import fixed_drives, known_folders, pretty
from .search import Searcher
from .session import HELP, Reply, Session

USE_COLOR = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
if USE_COLOR and sys.platform == "win32":
    os.system("")                         # turns on ANSI colours in the classic console


def c(text: str, code: str) -> str:
    return f"\033[{code}m{text}\033[0m" if USE_COLOR else text


def where(path: str) -> str:
    """Folder shown as a hierarchy: 'Desktop > Sem3 > DBMS'."""
    return pretty(str(Path(path).parent))


def when(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%d %b %Y %H:%M") if ts else "-"


def size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return str(n)


# --- rendering ----------------------------------------------------------------
def render(reply: Reply) -> str:
    if reply.kind == "message":
        return reply.text
    if reply.kind == "results":
        return render_results(reply)
    if reply.kind == "similar":
        return render_similar(reply)
    if reply.kind == "inside":
        return render_inside(reply)
    return ""


def _terminal_snippet(snippet_html: str) -> str:
    import html as html_

    return html_.unescape(re.sub(r"<b>(.*?)</b>", lambda m: c(m.group(1), "1;33"), snippet_html))


def render_inside(reply: Reply) -> str:
    out = reply.inside
    took = f"{out.seconds:.1f} s" + (f", {out.read} read now" if out.read else ", all from memory")
    lines = [c(f"Looked inside {out.looked} file{'s' if out.looked != 1 else ''} for '{out.phrase}' ({took})", "2")]
    if not out.hits:
        lines.append(f"No page mentions '{out.phrase}'.")
    elif out.meaning_only:
        lines.append(c(f"No page has those words. Closest in meaning:", "33"))
    kinds = {"exact": "exact", "words": "all the words", "close": "close spelling", "meaning": "closest in meaning"}
    for n, (hit, r) in enumerate(zip(out.hits, reply.items or []), 1):
        more = f", {hit.pages} pages match" if hit.pages > 1 else ""
        lines.append(f"\n{c(f'{n:>2}.', '1')} {c(r.name, '1;36')}   {c(hit.page, '1')}   {c(kinds[hit.kind] + more, '2')}")
        lines.append(f"    {_terminal_snippet(hit.snippet)}")
        lines.append(c(f"    {where(r.path)}", "2"))
    for path, why in out.skipped:
        lines.append(c(f"  skipped {Path(path).name}: {why}", "33"))
    if out.handwriting:
        lines.append(c(f"\n{len(out.handwriting)} file(s) have handwritten pages not read yet. "
                       "Say 'read handwriting' to read them too (slow: a local vision model).", "33"))
    lines.append(c("\nTry: 'open 1', 'show 2 in folder', 'the one that mentions ...' again to narrow, 'back'", "2"))
    return "\n".join(lines)


def render_results(reply: Reply) -> str:
    pq, out = reply.query, reply.outcome
    lines = [c(f"Understood: {pq.describe()}", "2")]
    lines += [c(f"  note: {n}", "33") for n in pq.notes]
    if not out.results:
        verb = "added" if pq.time_field == "arrived" else "saved"
        span = f" {verb} {pq.date_label}" if pq.date_label else ""
        place = f" in {pq.folder_label or pq.known_folder or pq.folder_phrase}" if (pq.folder_label or pq.known_folder or pq.folder_phrase) else ""
        lines.append(f"No files{place}{span} match '{pq.topic or 'anything'}'"
                     + (f" ({out.total} files indexed)." if out.total else "."))
        for r in out.outside:
            lines.append(f"\nClosest match saved at another time:\n {c(' 1.', '1')} {c(r.name, '1;36')}"
                         f"\n    saved {when(r.modified)}   {c(where(r.path), '2')}")
            lines.append(c("\nTry: 'open 1', 'find similar copies of it'", "2"))
        return "\n".join(lines)
    if out.weak:
        lines.append(c("No strong match - closest files:", "33"))
    for n, r in enumerate(out.results, start=reply.offset + 1):
        badge = c("  <- best answer", "32") if n == 1 and not out.weak and pq.sort != "relevance" else ""
        lines.append(f"\n{c(f'{n:>2}.', '1')} {c(r.name, '1;36')}{badge}")
        stamp = (f"added {when(r.arrived)}" if pq.time_field == "arrived" and r.arrived
                 else f"saved {when(r.modified)}")
        lines.append(f"    {stamp}   {size(r.size)}   {c(where(r.path), '2')}")
        if r.copies:
            places = ", ".join(where(p) for p in r.copies[:3])
            lines.append(c(f"    +{len(r.copies)} exact cop{'y' if len(r.copies) == 1 else 'ies'} ({places})", "35"))
        if r.more_in_folder:
            lines.append(c(f"    +{r.more_in_folder} more file(s) in this folder", "35"))
        if r.snippet:
            lines.append(f"    \"{r.snippet[:220]}\"")
        if pq.topic:
            lines.append(c(f"    match {r.score:.2f}  (meaning {r.meaning:.2f}, name {r.name_score:.2f}, "
                           f"keyword {r.keyword:.2f})", "2"))
        if r.status in {"cloud", "too_big", "error", "empty", "binary", "secret"}:
            lines.append(c(f"    [{r.status}: name/date only, content not read]", "33"))
        elif r.status == "handwritten":
            lines.append(c("    [handwritten scan: name/date only until you run 'deskfind ocr']", "33"))
        elif r.status in {"ocr", "transcript"}:
            how = "OCR" if r.status == "ocr" else "handwriting transcript"
            lines.append(c(f"    [text from {how}; may contain recognition errors]", "2"))
    lines.append(c("\nTry: 'find similar copies of it', 'open 1', 'show it in folder', 'more'", "2"))
    return "\n".join(lines)


def render_similar(reply: Reply) -> str:
    s = reply.similar
    t = s.target
    lines = [f"Similar to: {c(t.name, '1;36')}  (saved {when(t.modified)})",
             c(f"            {where(t.path)}", "2")]
    if not s.groups:
        lines.append("\nNo files found.")
        return "\n".join(lines)
    n = 0
    for group, items in s.groups.items():
        lines.append(f"\n{c(group, '1;33')} ({len(items)})")
        for r in items:
            n += 1
            pct = f"{(r.similarity or 0) * 100:.0f}%"
            lines.append(f"  {c(f'{n:>2}.', '1')} {r.name}   {c(pct, '32')}   saved {when(r.modified)}")
            lines.append(c(f"      {where(r.path)}", "2"))
    lines.append(c("\nTry: 'open 2', 'show 3 in folder', 'similar to 4'", "2"))
    return "\n".join(lines)


# --- commands -----------------------------------------------------------------
def cmd_index(args) -> int:
    db = dbm.connect(args.db)
    existing = dbm.roots(db)
    targets: list[str] = []
    folders = list(args.folders)
    if args.pc:
        folders += fixed_drives()
        if not dbm.excludes(db):              # sensible first-time excludes, editable later
            dbm.set_excludes(db, default_excludes())
    known = known_folders()
    folders = [known.get(f.lower(), f) for f in folders]     # "index desktop downloads"
    for folder in folders:
        root = str(Path(folder).expanduser().resolve())
        if not Path(root).is_dir():
            print(f"Not a folder: {folder}")
            continue
        parent = next((e for e in existing if e.lower() == root.lower() or _under(root, e)), None)
        if parent:
            if parent.lower() != root.lower():
                print(f"{root} is inside {parent}, which is already indexed; rescanning that.")
            targets.append(parent)
            continue
        for child in [e for e in existing if _under(e, root)]:   # new root swallows old ones
            db.execute("UPDATE files SET root = ? WHERE root = ?", (root, child))
            db.execute("DELETE FROM roots WHERE path = ?", (child,))
        dbm.add_root(db, root)
        targets.append(root)
    if not folders:
        targets = existing
    targets = list(dict.fromkeys(targets))
    if not targets:
        print("Nothing to index. Usage: python -m deskfind index <folder>... | desktop | --pc")
        return 1

    if not os.environ.get("DESKFIND_EMBEDDER"):
        from .embedder import model_ready

        # Indexing is something you start: on a new PC it may fetch the model once (~90 MB).
        os.environ.setdefault("DESKFIND_DOWNLOAD", "1")
        if not model_ready():
            print("Preparing the search model (one time: converted locally, or a ~90 MB download)...", flush=True)

    def progress(stats):
        print(f"\r  {stats.summary()}" + " " * 4, end="", flush=True)

    for t in targets:
        print(f"\nIndexing {t}")
    stats = index_roots(db, targets, rebuild=args.rebuild, progress=progress)
    print()
    for m in stats.missing_roots:
        print(f"  skipped (folder not found, kept its entries): {m}")
    if stats.events and len(stats.events) <= 30:
        from .watch import describe_events
        print("\n".join(describe_events(stats, pretty)))
    print("Done. Try:  python -m deskfind chat     (or keep it live:  python -m deskfind watch)")
    return 0


def default_excludes() -> list[str]:
    """System and program folders: never what someone means by 'my files'."""
    out = []
    for drive in fixed_drives():
        for sub in ("Windows", "Program Files", "Program Files (x86)", "ProgramData", "Recovery",
                    "System Volume Information", "$Recycle.Bin", "Intel", "AMD", "NVIDIA", "OneDriveTemp"):
            out.append(os.path.join(drive, sub))
    home = Path.home()
    out += [str(home / "AppData"), str(home / "scoop"), str(home / ".cache")]
    out.append(str(config.default_db_path().parent))          # deskfind's own index
    return out


def cmd_exclude(args) -> int:
    db = dbm.connect(args.db)
    current = dbm.excludes(db)
    if args.remove:
        keep = [e for e in current if norm(e) not in {norm(str(Path(x).resolve())) for x in args.folders}]
        dbm.set_excludes(db, keep)
        print(f"Removed {len(current) - len(keep)} exclusion(s). Run 'deskfind index' to pick those folders up.")
        return 0
    if not args.folders:
        print("Excluded folders:" if current else "Nothing excluded.")
        for e in current:
            print(f"  {e}")
        return 0
    added = [str(Path(f).expanduser().resolve()) for f in args.folders]
    dbm.set_excludes(db, list(dict.fromkeys(current + added)))
    dropped = 0
    for e in added:                                   # forget what is already indexed there
        ids = [r[0] for r in db.execute("SELECT id, path FROM files").fetchall()
               if norm(r[1]).startswith(norm(e) + "\\") or norm(r[1]).startswith(norm(e) + "/")]
        dbm.delete_files(db, ids)
        dbm.delete_folders_under(db, e, set())
        dropped += len(ids)
    dbm.bump_version(db)
    db.commit()
    print(f"Excluded {len(added)} folder(s); removed {dropped:,} files from the index.")
    return 0


def cmd_ocr(args) -> int:
    """Transcribe handwritten scans with a local vision model (LM Studio / Ollama)."""
    from . import handwriting, ocr

    if args.action:
        return cmd_ocr_auto(args)
    db = dbm.connect(args.db)
    queue = handwriting.waiting(db, max_pages=args.pages)
    done = db.execute("SELECT COUNT(*) FROM files WHERE status IN ('ocr', 'transcript')").fetchone()[0]
    pages = sum(s.pages_left for s in queue if s.pages is not None)
    print(f"Scanned PDFs already readable: {done}.  Handwritten scans waiting: {len(queue)} ({pages} pages).")
    if args.list or not queue:
        for s in queue:
            left = "?" if s.pages is None else f"{s.pages_left} page{'s' * (s.pages_left != 1)}"
            print(f"  {pretty(s.path)}  ({left}{f', {s.pages_done} already read' if s.pages_done else ''})")
        return 0
    url = args.url or dbm.get_meta(db, "vision_url") or config.VISION_URL
    models = ocr.vision_models(url)
    if not models:
        print(f"\nNo vision model is being served at {url}. Start one locally, e.g. with LM Studio:")
        print("  lms server start")
        print("  lms load google/gemma-4-e4b --gpu max     (any model that accepts images)")
        print("or Ollama:  ollama pull gemma3:4b   then   deskfind ocr --url http://localhost:11434/v1")
        return 1
    model = args.model or dbm.get_meta(db, "vision_model")
    if model not in models:
        model = models[0]
    dbm.set_meta(db, "vision_url", url)
    dbm.set_meta(db, "vision_model", model)
    db.commit()
    print(f"Transcribing with {model} at {url} (nothing leaves this computer).")
    print("Fewest pages first; every page is saved, so you can stop any time (Ctrl+C) and resume.\n")
    roots = dbm.roots(db)
    line_open = False                                     # a "page k/n" line awaiting its newline

    def say(msg: str) -> None:
        nonlocal line_open
        if line_open:
            print()
            line_open = False
        if msg.startswith("["):                           # "[2/5] C:\\...\\file.pdf"
            head, _, path = msg.partition("] ")
            msg = f"{head}] {pretty(path)}"
        print(msg, flush=True)

    def progress(k: int, total: int) -> None:
        nonlocal line_open
        print(f"\r    page {k}/{total}", end="", flush=True)
        line_open = True

    result = handwriting.RunResult()
    try:
        result = handwriting.transcribe(db, queue[: args.limit], url, model, args.pages, say=say, progress=progress)
    except KeyboardInterrupt:
        result.stopped = "stopped by you"
    if result.stopped:
        hint = " Close some apps (or unload other models) and" if "memory" in result.stopped else ""
        say(f"    Stopping: {result.stopped}.{hint} Run 'deskfind ocr' again to continue; pages already read are kept.")
    if result.finished:
        # Index once at the end, so the embedding model is not loaded while the vision
        # model is still busy (both together need a lot of memory).
        print(f"\nIndexing {len(result.finished)} transcribed file(s)...", flush=True)
        index_roots(db, roots, only=sorted({str(Path(p).parent) for p in result.finished}), force=result.finished)
        print("Done. These files are now searchable by what is written in them.")
    return 0


def cmd_ocr_auto(args) -> int:
    """`deskfind ocr auto on [folders] | off | status`: transcribe while you are away."""
    from . import autoocr, handwriting
    from .watch import InstanceLock

    words = [a.lower() for a in args.action]
    if words[0] != "auto" or len(words) > 1 and words[1] not in ("on", "off", "status"):
        print("Usage: deskfind ocr auto on [folders...] | off | status")
        return 2
    action = words[1] if len(words) > 1 else "status"
    db = dbm.connect(args.db)
    if action == "on":
        known = known_folders()
        scope = []
        for f in args.action[2:] or ["desktop"]:
            folder = known.get(f.lower(), f)
            if len(folder) == 2 and folder[1] == ":":            # "A:" means the drive
                folder += "\\"
            path = str(Path(folder).expanduser().resolve())
            if not Path(path).is_dir():
                print(f"Not a folder: {f}")
                return 1
            scope.append(path)
        autoocr.set_settings(db, True, list(dict.fromkeys(scope)))
        db.commit()
        print("Automatic handwriting OCR is on.")
    elif action == "off":
        autoocr.set_settings(db, False)
        db.commit()
        print("Automatic handwriting OCR is off (a run in progress stops after its current page).")
    on, scope = autoocr.settings(db)
    print(f"  Status:   {'on' if on else 'off'}")
    print(f"  Folders:  {', '.join(pretty(s) for s in scope) or '-'}")
    queue = handwriting.waiting(db, scope, config.VISION_MAX_PAGES)
    pages = sum(s.pages_left for s in queue if s.pages is not None)
    print(f"  Waiting:  {len(queue)} handwritten scan(s), {pages} page(s)")
    print(f"  Runs when: no keyboard/mouse for {config.OCR_AUTO_IDLE_MINUTES} min, plugged in, nothing full "
          f"screen, {config.OCR_AUTO_LOAD_GB:g} GB RAM free ({config.OCR_AUTO_RUN_GB:g} GB if the model is "
          f"already loaded); pauses the moment you come back")
    if on:
        probes = autoocr.Probes()
        plan = autoocr.make_plan(db, probes, autoocr.LmStudio(), idle_minutes=0)   # everything but idleness
        idle, free = probes.idle_seconds(), probes.free_gb()
        print(f"  Right now: {plan.blocker or 'ready once you leave the PC'}"
              + (f"  (RAM free: {free:.1f} GB" if free is not None else "  (")
              + (f", idle {idle / 60:.0f} min)" if idle is not None else ")"))
    last = autoocr.last_run(db)
    if last:
        print(f"  Last run: {when(last['time'])}: {last['pages']} page(s), {last['finished']} file(s) "
              f"finished; {last['ended']}")
    if on and not InstanceLock(args.db).holder_pid():
        print("  Note: the watcher is not running, and it is what does this. Start it with "
              "'deskfind watch --background' or log in again (autostart).")
    return 0


def cmd_recent(args) -> int:
    session = _session(args)
    print(session.recent(args.limit))
    return 0


def cmd_watch(args) -> int:
    import logging
    import time

    from .watch import InstanceLock, Watcher, describe_events, log_to_file, set_low_priority

    db = dbm.connect(args.db)
    roots = dbm.roots(db)
    db.close()
    if not roots:
        print("Nothing indexed yet. Run:  python -m deskfind index --pc   (or a folder)")
        return 1
    log = logging.getLogger("deskfind.watch")
    if args.background:
        # pythonw has no console: whatever happens must end up in the log, or it is invisible.
        log_path = log_to_file(args.db)
        if NO_CONSOLE:                        # tracebacks, also from threads, go to watch.err
            sys.stderr = open(log_path.with_name("watch.err"), "a", encoding="utf-8", buffering=1)
        log.info("starting in the background (pid %s); first scan in %.0f s", os.getpid(), args.delay)
    pid = InstanceLock(args.db).holder_pid()
    if pid:
        log.info("another watcher is already running (pid %s); this one exits", pid)
        print(f"A watcher is already running (pid {pid}). Stop it with:  python -m deskfind stop")
        return 1
    if args.background:                       # started at login: no window, be polite
        set_low_priority()
        time.sleep(args.delay)                # let Windows and your other apps start first
    else:
        print("Watching:", ", ".join(roots))
        print("New, moved, renamed and deleted files are indexed within seconds. Ctrl+C to stop.", flush=True)

    def report(stats):
        if stats.events and not args.background:
            print(f"[{datetime.now():%H:%M:%S}] {len(stats.events)} change(s)")
            print("\n".join(describe_events(stats, pretty)), flush=True)

    watcher = Watcher(args.db, quiet_seconds=args.quiet, reconcile_minutes=args.reconcile, report=report,
                      idle_minutes=args.idle, background=args.background)
    try:
        watcher.run()
    except KeyboardInterrupt:
        print("\nStopped.")
    except RuntimeError as err:               # lost the race with another watcher
        log.info("not started: %s", err)
        print(err)
        return 1
    except BaseException:
        log.exception("watcher crashed")      # visible in watch.log even without a console
        raise
    log.info("watcher stopped")
    return 0


def cmd_worker(args) -> int:
    from .watch import worker_main

    return worker_main(args.db)


def cmd_stop(args) -> int:
    import subprocess

    from .watch import InstanceLock

    pid = InstanceLock(args.db).holder_pid()
    if not pid:
        print("No watcher is running.")
        return 0
    subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)   # it and its worker
    print(f"Stopped the watcher (pid {pid}).")
    return 0


def _has_qt() -> bool:
    try:
        import PySide6.QtWidgets  # noqa: F401
        return True
    except ImportError:
        return False


def cmd_tray(args) -> int:
    """The desktop app: tray icon, search box on a global shortcut, live watcher."""
    if not _has_qt():
        print("The tray app needs PySide6:  pip install PySide6-Essentials==6.9.1")
        return 1
    from .tray import parse_hotkey, run_tray
    from .watch import log_to_file

    if args.quit:
        return run_tray(args.db, quit_running=True)

    if args.hotkey:
        try:
            parse_hotkey(args.hotkey)
        except ValueError as err:
            print(err)
            return 2
        db = dbm.connect(args.db)
        dbm.set_meta(db, "tray_hotkey", args.hotkey.lower())     # remembered for next time
        db.commit()
        db.close()
    log_to_file(args.db)
    if args.background and NO_CONSOLE:
        sys.stderr = open(Path(args.db).with_name("watch.err"), "a", encoding="utf-8", buffering=1)
    return run_tray(args.db, hotkey=args.hotkey, background=args.background,
                    delay=args.delay if args.background else 0)


def cmd_autostart(args) -> int:
    from .watch import InstanceLock, autostart_command, autostart_get, autostart_remove, autostart_set

    if sys.platform != "win32":
        print("Start-at-login is only set up automatically on Windows.")
        return 1
    what = "tray" if _has_qt() else "watch"                  # the app if it can run, else the watcher
    if args.action == "on":
        autostart_set(autostart_command(args.db, what))
        if what == "tray":
            print("deskfind will start in the tray when you log in: search with its shortcut, files "
                  "watched in the background (starts working 1 minute after login).")
        else:
            print("The watcher will start 2 minutes after you log in (low priority, no window).")
        print("Turn off any time:  python -m deskfind autostart off   (or Settings > Apps > Startup)")
        print(f"Log: {Path(args.db).with_name('watch.log')}")
    elif args.action == "off":
        print("Start at login turned off." if autostart_remove() else "It was not set to start at login.")
    current = autostart_get()
    pid = InstanceLock(args.db).holder_pid()
    if args.action == "status":
        print(f"Start at login: {'on' if current else 'off'}")
        print(f"Watcher running now: {'yes (pid %s)' % pid if pid else 'no'}")
        if current and current != autostart_command(args.db, what):
            print("Note: the start-up entry points to another copy; run 'autostart on' to update it.")
    return 0


def _session(args) -> Session:
    db = dbm.connect(args.db)
    return Session(Searcher(db), use_llm=args.llm)


def _ensure_indexed(db, folder: str) -> str | None:
    """The folder as indexed (indexing it first if needed, and keeping it); None if not a folder."""
    root = str(Path(folder).expanduser().resolve())
    if not Path(root).is_dir():
        return None
    existing = dbm.roots(db)
    if not any(e.lower() == root.lower() or _under(root, e) for e in existing):
        print(f"{root} is not indexed yet; reading it now (it stays in deskfind and is kept up to date).",
              flush=True)
        for child in [e for e in existing if _under(e, root)]:
            db.execute("UPDATE files SET root = ? WHERE root = ?", (root, child))
            db.execute("DELETE FROM roots WHERE path = ?", (child,))
        dbm.add_root(db, root)
        index_roots(db, [root], progress=lambda st: print(f"\r  {st.summary()}    ", end="", flush=True))
        print()
    return root


def cmd_ask(args) -> int:
    session = _session(args)
    folder = None
    if args.inside_folder:
        folder = _ensure_indexed(session.searcher.db, args.inside_folder)
        if folder is None:
            print(f"Not a folder: {args.inside_folder}")
            return 1
    print(render(session.handle(" ".join(args.query), folder=folder)))
    return 0


def cmd_inside(args) -> int:
    """Look inside the given files (folders: the files directly in them) for a phrase."""
    session = _session(args)
    paths = []
    for raw in args.paths:
        p = Path(raw).expanduser().resolve()
        if p.is_dir():                                    # only kinds of file it can read
            from .inside import READABLE

            paths += sorted(str(f) for f in p.iterdir() if f.is_file()
                            and (f.suffix.lower() in READABLE or f.suffix.lower() in config.SUPPORTED))
        elif p.is_file():
            paths.append(str(p))
        else:
            print(f"Not found: {raw}")
    if not paths:
        return 1
    if len(paths) > config.INSIDE_MAX_FILES:
        print(c(f"Looking inside the first {config.INSIDE_MAX_FILES} of {len(paths)} files.", "33"))

    def progress(done, total, name, detail):
        print(f"\r  {done}/{total} {name[:40]} {detail}".ljust(90)[:90], end="", flush=True)

    reply = session.inside(args.phrase, paths, handwriting=args.handwriting, progress=progress)
    print("\r" + " " * 90 + "\r", end="")
    print(render(reply))
    return 0 if reply.kind == "inside" and reply.inside.hits else 1


def cmd_similar(args) -> int:
    session = _session(args)
    file_id = session.searcher.id_for_path(args.path)
    if file_id is None:
        print(f"Not in the index: {args.path}")
        return 1
    outcome = session.searcher.find_similar(file_id)
    print(render(Reply("similar", similar=outcome)))
    return 0


def cmd_chat(args) -> int:
    print("Loading index and model...", flush=True)
    session = _session(args)
    session.searcher.embedder.encode(["warm up"])
    watcher = None
    if args.watch:
        from .watch import InstanceLock, Watcher

        if InstanceLock(args.db).holder_pid():
            print("A background watcher is already keeping the index current.")
        else:
            watcher = Watcher(args.db)       # keeps the index current while you chat
            watcher.start()
    print(f"{session.searcher.n:,} files indexed{' (live)' if watcher else ''}. "
          "Type 'help' for examples, 'quit' to leave.\n")
    try:
        while True:
            try:
                text = input(c("deskfind> ", "1;34"))
            except (EOFError, KeyboardInterrupt):
                print()
                return 0
            reply = session.handle(text)
            if reply.kind == "quit":
                return 0
            out = render(reply)
            if out:
                print(out + "\n")
    finally:
        if watcher:
            watcher.stop()


def cmd_stats(args) -> int:
    print(_session(args).stats())
    return 0


def cmd_remove_root(args) -> int:
    db = dbm.connect(args.db)
    root = str(Path(args.folder).expanduser().resolve())
    match = next((r for r in dbm.roots(db) if r.lower() == root.lower()), None)
    if not match:
        print(f"Not an indexed folder: {root}")
        return 1
    print(f"Removed {dbm.remove_root(db, match)} files from the index.")
    return 0


def cmd_model(args) -> int:
    """Where the ONNX search model is, and making it: convert a local PyTorch copy or download."""
    from . import embedder as E

    folder = E.model_dir()
    if args.action == "convert":
        print("Converting the local PyTorch copy to ONNX (needs torch, transformers and onnx)...", flush=True)
        try:
            E.export_from_torch()
        except Exception as err:
            print(f"Could not convert: {type(err).__name__}: {err}")
            print("Download the ready-made ONNX model instead:  deskfind model download")
            return 1
    elif args.action == "download":
        if config.FROZEN and E.model_ready():
            print("The installed app comes with its search model; nothing to download.")
            return 0
        print(f"Downloading {config.EMBED_MODEL} (ONNX, about 90 MB) from Hugging Face...", flush=True)
        try:
            E.download()
        except ImportError:
            print("Downloading needs huggingface_hub:  pip install huggingface-hub==0.34.3")
            return 1
    print(f"Model:   {config.EMBED_MODEL}")
    print(f"Folder:  {folder}")
    if E.model_ready():
        size = sum(f.stat().st_size for f in folder.iterdir()) / 1e6
        print(f"Status:  ready ({size:.0f} MB)")
    else:
        print("Status:  not there yet. 'deskfind model convert' (uses a local PyTorch copy, no download) "
              "or 'deskfind model download' (about 90 MB)")
    print(f"In use:  {type(E.get_embedder()).__name__}")
    return 0


def cmd_voice(args) -> int:
    """Speak instead of typing: the speech model, the language, and trying the microphone."""
    from . import voice as V

    db = dbm.connect(args.db)
    language = dbm.get_meta(db, "voice_language") or "en"
    action, rest = (args.action or ["status"])[0], (args.action or [])[1:]
    if action == "language":
        if rest:
            code = rest[0].lower()
            known = None
            if V.voice_ready():
                known = json.loads((V.voice_dir() / "voice.json").read_text(encoding="utf-8"))["languages"]
            if code != "auto" and known is not None and code not in known:
                print(f"Not a language Whisper knows: {code}. Examples: en, hi, te, ta, auto")
                return 2
            dbm.set_meta(db, "voice_language", code)
            db.commit()
            language = code
        print(f"Voice language: {language}" + ("  (detected each time)" if language == "auto" else ""))
        print("Change it with:  deskfind voice language <code>   e.g. en, hi, te, ta, or auto")
        return 0
    db.close()
    if action in ("convert", "download"):
        if config.FROZEN and V.voice_ready():
            print("The installed app comes with its speech model; nothing to do.")
            return 0
        print("Converting Whisper base to ONNX (needs torch, transformers and onnx)"
              + ("; downloading it first if needed (~290 MB)" if action == "download" else "") + "...", flush=True)
        try:
            V.export_from_torch(allow_download=action == "download")
        except Exception as err:
            print(f"Could not convert: {type(err).__name__}: {err}")
            if action == "convert":
                print("If Whisper base is not on this PC yet:  deskfind voice download")
            return 1
    if action in ("transcribe", "listen"):
        transcriber = V.Transcriber(language)
        try:
            if action == "transcribe":
                if not rest:
                    print("Which file?  deskfind voice transcribe recording.wav")
                    return 2
                heard = transcriber.transcribe(V.read_wav(Path(rest[0])))
                problem = None
            else:
                import threading

                print("Listening... speak now (it stops when you pause; Ctrl+C to cancel).", flush=True)
                audio, ep = V.Microphone().record(threading.Event())
                heard = transcriber.transcribe(audio) if ep.heard_speech else None
                problem = V.explain(ep, heard)
        except V.VoiceUnavailable as err:
            print(err)
            return 1
        if problem:
            print(problem)
            return 1
        print(f"Heard:   {heard.text}")
        print(f"Query:   {V.tidy(heard.text)}")
        print(f"         {heard.language}, {heard.seconds:.2f} s, no-speech {heard.no_speech:.0%}")
        return 0
    print(f"Model:    {V.VOICE_MODEL} on ONNX Runtime (runs on this PC; nothing is uploaded)")
    print(f"Folder:   {V.voice_dir()}")
    if V.voice_ready():
        size = sum(f.stat().st_size for f in V.voice_dir().iterdir()) / 1e6
        print(f"Status:   ready ({size:.0f} MB)")
    else:
        print("Status:   not there yet. 'deskfind voice convert' (from the Hugging Face cache, no download) "
              "or 'deskfind voice download'")
    print(f"Language: {language}")
    try:
        print(f"Mic:      {V.default_microphone() or 'none found'}")
    except V.VoiceUnavailable as err:
        print(f"Mic:      {err}")
    return 0


def cmd_demo(args) -> int:
    from .demo import make_demo_corpus

    files = make_demo_corpus(args.folder)
    print(f"Created {len(files)} demo files in {Path(args.folder).resolve()}")
    print(f'Next:  python -m deskfind index "{args.folder}"   then   python -m deskfind chat')
    return 0


def main(argv=None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(prog="deskfind", description="Smart local file search.",
                                     epilog=HELP, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", type=Path, default=config.default_db_path(), help="index file (default: %(default)s)")
    parser.add_argument("--llm", action="store_true", help="use a local Ollama model to understand queries")
    sub = parser.add_subparsers(dest="command", required=True, metavar="command")

    p = sub.add_parser("index", help="add folders (or 'desktop', 'downloads', --pc) and index; none = rescan all")
    p.add_argument("folders", nargs="*")
    p.add_argument("--pc", action="store_true", help="index every local drive (system folders excluded)")
    p.add_argument("--rebuild", action="store_true", help="re-read every file")
    p.set_defaults(func=cmd_index)

    p = sub.add_parser("exclude", help="list, add or remove (--remove) excluded folders")
    p.add_argument("folders", nargs="*")
    p.add_argument("--remove", action="store_true")
    p.set_defaults(func=cmd_exclude)

    p = sub.add_parser("ocr", help="read handwritten scans with a local vision model; 'ocr auto on' does it while you're away")
    p.add_argument("action", nargs="*", metavar="auto on [folders] | auto off | auto status",
                   help="transcribe automatically while you are away from the PC (default folder: Desktop)")
    p.add_argument("--list", action="store_true", help="only list the scans waiting")
    p.add_argument("--url", help=f"OpenAI-compatible server (default {config.VISION_URL})")
    p.add_argument("--model", help="model id (default: the first one served)")
    p.add_argument("--limit", type=int, default=1000, help="at most this many files")
    p.add_argument("--pages", type=int, default=config.VISION_MAX_PAGES, help="pages per file")
    p.set_defaults(func=cmd_ocr)

    p = sub.add_parser("recent", help="recently added, moved, renamed and deleted files")
    p.add_argument("--limit", type=int, default=25)
    p.set_defaults(func=cmd_recent)

    p = sub.add_parser("watch", help="keep the index up to date live")
    p.add_argument("--quiet", type=float, default=2.0, help="seconds of calm before rescanning a folder")
    p.add_argument("--reconcile", type=float, default=15.0, help="minutes between full safety scans")
    p.add_argument("--idle", type=float, default=5.0, help="minutes before the indexing worker exits")
    p.add_argument("--background", action="store_true", help="no output, log to file, low priority")
    p.add_argument("--delay", type=float, default=120.0, help="with --background: seconds to wait first")
    p.set_defaults(func=cmd_watch)

    p = sub.add_parser("tray", help="the desktop app: tray icon + search box on a shortcut (Alt+Space)")
    p.add_argument("--hotkey", help="global shortcut, e.g. alt+space or ctrl+shift+f (remembered)")
    p.add_argument("--background", action="store_true", help="started at login: no window at first")
    p.add_argument("--delay", type=float, default=60.0, help="with --background: seconds before work starts")
    p.add_argument("--quit", action="store_true", help="close the running tray app")
    p.set_defaults(func=cmd_tray)

    p = sub.add_parser("autostart", help="start deskfind when you log in: on | off | status")
    p.add_argument("action", choices=["on", "off", "status"], nargs="?", default="status")
    p.set_defaults(func=cmd_autostart)

    sub.add_parser("stop", help="stop the running watcher").set_defaults(func=cmd_stop)
    sub.add_parser("_worker").set_defaults(func=cmd_worker)          # internal: used by watch

    p = sub.add_parser("ask", help='one question, e.g. ask "last lab manual in nov"')
    p.add_argument("query", nargs="+")
    p.add_argument("--in", dest="inside_folder", metavar="FOLDER",
                   help="only search in this folder (indexed first if it is new)")
    p.set_defaults(func=cmd_ask)

    p = sub.add_parser("inside", help='read files completely and find a phrase: inside "ER diagram" FILE...')
    p.add_argument("phrase")
    p.add_argument("paths", nargs="+", metavar="FILE_OR_FOLDER")
    p.add_argument("--handwriting", action="store_true", help="also read handwritten pages (slow, local vision model)")
    p.set_defaults(func=cmd_inside)

    p = sub.add_parser("similar", help="copies / versions of a given file")
    p.add_argument("path")
    p.set_defaults(func=cmd_similar)

    p = sub.add_parser("chat", help="interactive search with memory")
    p.add_argument("--watch", action="store_true", help="also watch for file changes while chatting")
    p.set_defaults(func=cmd_chat)
    sub.add_parser("stats", help="what is indexed").set_defaults(func=cmd_stats)

    p = sub.add_parser("remove-root", help="stop indexing a folder")
    p.add_argument("folder")
    p.set_defaults(func=cmd_remove_root)

    p = sub.add_parser("demo", help="create a sample student folder to try it on")
    p.add_argument("folder", nargs="?", default="demo_corpus")
    p.set_defaults(func=cmd_demo)

    p = sub.add_parser("model", help="the search model (ONNX): status | convert | download")
    p.add_argument("action", choices=["status", "convert", "download"], nargs="?", default="status")
    p.set_defaults(func=cmd_model)

    p = sub.add_parser("voice", help="speak instead of typing: status | convert | download | listen | "
                                     "transcribe FILE | language CODE")
    p.add_argument("action", nargs="*", metavar="status | convert | download | listen | transcribe FILE | language CODE")
    p.set_defaults(func=cmd_voice)

    args = parser.parse_args(argv)
    from .embedder import ModelMissing

    try:
        return args.func(args)
    except ModelMissing as err:
        print(f"Search model missing: {err}")
        return 1
