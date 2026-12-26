# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Navadeep Pantulwar
"""Command line: index folders, ask questions, chat."""
from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime
from pathlib import Path

from . import config, db as dbm
from .indexer import _under, index_roots
from .search import Searcher
from .session import HELP, Reply, Session

USE_COLOR = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
if USE_COLOR and sys.platform == "win32":
    os.system("")                         # turns on ANSI colours in the classic console


def c(text: str, code: str) -> str:
    return f"\033[{code}m{text}\033[0m" if USE_COLOR else text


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
    return ""


def render_results(reply: Reply) -> str:
    pq, out = reply.query, reply.outcome
    lines = [c(f"Understood: {pq.describe()}", "2")]
    lines += [c(f"  note: {n}", "33") for n in pq.notes]
    if not out.results:
        where = f" saved {pq.date_label}" if pq.date_label else ""
        lines.append(f"No files{where} match '{pq.topic or 'anything'}'"
                     + (f" ({out.total} files indexed)." if out.total else "."))
        for r in out.outside:
            lines.append(f"\nClosest match saved at another time:\n {c(' 1.', '1')} {c(r.name, '1;36')}"
                         f"\n    saved {when(r.modified)}   {c(str(Path(r.path).parent), '2')}")
            lines.append(c("\nTry: 'open 1', 'find similar copies of it'", "2"))
        return "\n".join(lines)
    if out.weak:
        lines.append(c("No strong match - closest files:", "33"))
    for n, r in enumerate(out.results, start=reply.offset + 1):
        badge = c("  <- best answer", "32") if n == 1 and not out.weak and pq.sort != "relevance" else ""
        lines.append(f"\n{c(f'{n:>2}.', '1')} {c(r.name, '1;36')}{badge}")
        lines.append(f"    saved {when(r.modified)}   {size(r.size)}   {c(str(Path(r.path).parent), '2')}")
        if r.copies:
            where = ", ".join(str(Path(p).parent.name) for p in r.copies[:3])
            lines.append(c(f"    +{len(r.copies)} exact cop{'y' if len(r.copies) == 1 else 'ies'} ({where})", "35"))
        if r.snippet:
            lines.append(f"    \"{r.snippet[:220]}\"")
        if pq.topic:
            lines.append(c(f"    match {r.score:.2f}  (meaning {r.meaning:.2f}, name {r.name_score:.2f}, "
                           f"keyword {r.keyword:.2f})", "2"))
        if r.status in {"cloud", "too_big", "error", "empty"}:
            lines.append(c(f"    [{r.status}: name/date only, content not read]", "33"))
    lines.append(c("\nTry: 'find similar copies of it', 'open 1', 'show it in folder', 'more'", "2"))
    return "\n".join(lines)


def render_similar(reply: Reply) -> str:
    s = reply.similar
    t = s.target
    lines = [f"Similar to: {c(t.name, '1;36')}  (saved {when(t.modified)})",
             c(f"            {Path(t.path).parent}", "2")]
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
            lines.append(c(f"      {Path(r.path).parent}", "2"))
    lines.append(c("\nTry: 'open 2', 'show 3 in folder', 'similar to 4'", "2"))
    return "\n".join(lines)


# --- commands -----------------------------------------------------------------
def cmd_index(args) -> int:
    db = dbm.connect(args.db)
    existing = dbm.roots(db)
    targets: list[str] = []
    for folder in args.folders:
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
    if not args.folders:
        targets = existing
    targets = list(dict.fromkeys(targets))
    if not targets:
        print("Nothing to index. Usage: python -m deskfind index <folder> [<folder> ...]")
        return 1

    if not os.environ.get("DESKFIND_EMBEDDER"):
        print("Loading embedding model (the first run downloads about 90 MB)...", flush=True)

    def progress(stats):
        print(f"\r  {stats.summary()}" + " " * 4, end="", flush=True)

    for t in targets:
        print(f"\nIndexing {t}")
    stats = index_roots(db, targets, rebuild=args.rebuild, progress=progress)
    print()
    for m in stats.missing_roots:
        print(f"  skipped (folder not found, kept its entries): {m}")
    print("Done. Try:  python -m deskfind chat")
    return 0


def _session(args) -> Session:
    db = dbm.connect(args.db)
    return Session(Searcher(db), use_llm=args.llm)


def cmd_ask(args) -> int:
    session = _session(args)
    print(render(session.handle(" ".join(args.query))))
    return 0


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
    print(f"{session.searcher.n} files indexed. Type 'help' for examples, 'quit' to leave.\n")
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
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("index", help="add folders and (re)index them; no folder = rescan all")
    p.add_argument("folders", nargs="*")
    p.add_argument("--rebuild", action="store_true", help="re-read every file")
    p.set_defaults(func=cmd_index)

    p = sub.add_parser("ask", help='one question, e.g. ask "last lab manual in nov"')
    p.add_argument("query", nargs="+")
    p.set_defaults(func=cmd_ask)

    p = sub.add_parser("similar", help="copies / versions of a given file")
    p.add_argument("path")
    p.set_defaults(func=cmd_similar)

    sub.add_parser("chat", help="interactive search with memory").set_defaults(func=cmd_chat)
    sub.add_parser("stats", help="what is indexed").set_defaults(func=cmd_stats)

    p = sub.add_parser("remove-root", help="stop indexing a folder")
    p.add_argument("folder")
    p.set_defaults(func=cmd_remove_root)

    p = sub.add_parser("demo", help="create a sample student folder to try it on")
    p.add_argument("folder", nargs="?", default="demo_corpus")
    p.set_defaults(func=cmd_demo)

    args = parser.parse_args(argv)
    return args.func(args)
