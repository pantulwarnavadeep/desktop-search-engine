# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Navadeep Pantulwar
"""Whole-PC behaviour: folder hierarchy, moves/renames, 'added' time, places, tiers, live watching."""
import os
import shutil
import time
from datetime import datetime
from pathlib import Path

import pytest

from deskfind import config, db as dbm
from deskfind.indexer import index_roots
from deskfind.places import pretty, set_known_folders
from deskfind.query_parser import parse_query
from deskfind.search import Searcher
from deskfind.session import Session

LAB = ("DBMS lab manual experiment 6 normalization. Aim: decompose relations into third normal form "
       "and BCNF. Procedure: identify functional dependencies, compute closures, find candidate keys. ")


@pytest.fixture()
def pc(tmp_path):
    """A tiny 'PC': Desktop and Downloads known folders under one root."""
    root = tmp_path / "C"
    desk, down = root / "Users" / "me" / "Desktop", root / "Users" / "me" / "Downloads"
    for rel, text in {
        desk / "Sem3" / "DBMS" / "lab_manual_exp6.txt": LAB * 3,
        desk / "Sem3" / "ML" / "assignment2.md": "Linear regression gradient descent loss curves " * 20,
        desk / "todo.txt": "buy milk, submit dbms record",
        down / "syllabus.txt": "Course syllabus for semester three: DBMS, ML, OS " * 5,
    }.items():
        rel.parent.mkdir(parents=True, exist_ok=True)
        rel.write_text(text)
    (desk / "Sem3" / "trip.jpg").write_bytes(b"\xff\xd8\xff" + b"jpegdata" * 100)
    set_known_folders({"desktop": str(desk), "downloads": str(down)})
    db = dbm.connect(tmp_path / "index.db")
    dbm.add_root(db, str(root))
    stats = index_roots(db, [str(root)])
    yield root, desk, down, db, stats
    set_known_folders(None)
    db.close()


def session_for(db):
    return Session(Searcher(db), now=datetime.now(), opener=lambda p: None, revealer=lambda p: None)


def test_folder_tree_is_stored(pc):
    root, desk, _, db, stats = pc
    assert stats.new == 5 and stats.events == []           # first scan: no "added" flood
    path, parent = db.execute(
        "SELECT f.path, p.path FROM folders f JOIN folders p ON p.id = f.parent_id WHERE f.name = 'DBMS'").fetchone()
    assert Path(parent) == desk / "Sem3"
    assert pretty(str(desk / "Sem3" / "DBMS")) == "Desktop > Sem3 > DBMS"


def test_tiers(pc):
    _, desk, _, db, _ = pc
    tier, status, card = db.execute("SELECT tier, status, card_emb FROM files WHERE name = 'trip.jpg'").fetchone()
    assert (tier, status) == ("name", "name") and card is not None   # findable by name, not read


def test_new_file_on_desktop_is_added_with_its_place(pc):
    root, desk, _, db, _ = pc
    new = desk / "Sem3" / "DBMS" / "lab_manual_exp7.txt"
    new.write_text("DBMS lab manual experiment 7 transactions and concurrency control " * 10)
    stats = index_roots(db, [str(root)])
    assert stats.new == 1 and [e[0] for e in stats.events] == ["added"]

    s = session_for(db)
    reply = s.handle("what did i add to my desktop today")
    found = [r.name for r in reply.outcome.results]
    assert found[0] == "lab_manual_exp7.txt" and "syllabus.txt" not in found   # newest arrival, Desktop only
    assert reply.query.time_field == "arrived" and reply.query.folder_label == "Desktop"
    assert "Added" not in s.recent() and "added" in s.recent()


def test_move_keeps_identity_and_vectors(pc):
    root, desk, down, db, _ = pc
    src = desk / "Sem3" / "DBMS" / "lab_manual_exp6.txt"
    fid, card = db.execute("SELECT id, card_emb FROM files WHERE name = ?", (src.name,)).fetchone()
    dest = down / "old" / src.name
    dest.parent.mkdir()
    shutil.move(src, dest)
    stats = index_roots(db, [str(root)])
    assert (stats.moved, stats.new, stats.removed) == (1, 0, 0)
    row = db.execute("SELECT id, path, card_emb FROM files WHERE name = ?", (src.name,)).fetchone()
    assert row[0] == fid and Path(row[1]) == dest
    assert db.execute("SELECT COUNT(*) FROM chunks WHERE file_id = ?", (fid,)).fetchone()[0] > 0

    s = session_for(db)
    s.handle("dbms lab manual experiment 6")
    assert "moved" in s.history() and "Desktop > Sem3 > DBMS" in s.history()


def test_rename_of_a_name_only_file(pc):
    root, desk, _, db, _ = pc
    (desk / "Sem3" / "trip.jpg").rename(desk / "Sem3" / "goa trip.jpg")
    stats = index_roots(db, [str(root)])
    assert stats.moved == 1 and stats.events[0][0] == "renamed"


def test_search_inside_a_named_folder(pc):
    _, _, _, db, _ = pc
    s = session_for(db)
    reply = s.handle("dbms in my sem3 folder")
    assert reply.query.folder_ids and "todo.txt" not in [r.name for r in reply.outcome.results]
    assert reply.outcome.results[0].name == "lab_manual_exp6.txt"
    reply = s.handle("dbms on desktop")
    assert "syllabus.txt" not in [r.name for r in reply.outcome.results]
    reply = s.handle("only in downloads")                  # narrows the previous search
    assert [r.name for r in reply.outcome.results] == ["syllabus.txt"]


def test_secrets_are_never_read(tmp_path):
    (tmp_path / "bank passwords.txt").write_text("hunter2")
    (tmp_path / "server.pem").write_text("-----BEGIN PRIVATE KEY-----")
    db = dbm.connect(tmp_path / "i.db")
    index_roots(db, [str(tmp_path)])
    rows = db.execute("SELECT name, status, preview FROM files WHERE name != 'i.db'").fetchall()
    assert {(n, s, p) for n, s, p in rows} == {("bank passwords.txt", "secret", None), ("server.pem", "secret", None)}
    assert db.execute("SELECT COUNT(*) FROM fts WHERE fts MATCH 'hunter2'").fetchone()[0] == 0


def test_bulk_folders_and_binary_text(tmp_path):
    data = tmp_path / "dataset"
    data.mkdir()
    for i in range(config.BULK_THRESHOLD + 1):
        (data / f"img_{i}.bmp").write_bytes(b"BM")
    (tmp_path / "dump.txt").write_bytes(b"MZ\x00\x00binary")
    db = dbm.connect(tmp_path / "i.db")
    index_roots(db, [str(tmp_path)])
    assert db.execute("SELECT COUNT(*) FROM files WHERE status = 'bulk' AND card_emb IS NULL").fetchone()[0] == 201
    assert db.execute("SELECT status FROM files WHERE name = 'dump.txt'").fetchone()[0] == "binary"


def test_scoped_rescan_only_touches_that_folder(pc):
    root, desk, down, db, _ = pc
    (down / "syllabus.txt").unlink()                       # outside the scope: not noticed yet
    (desk / "Sem3" / "ML" / "notes.md").write_text("Notes on overfitting and regularization " * 5)
    stats = index_roots(db, [str(root)], only=[str(desk / "Sem3" / "ML")])
    assert (stats.new, stats.removed) == (1, 0)
    assert index_roots(db, [str(root)]).removed == 1        # the full reconcile catches it


def test_exact_copies_of_unread_files(pc):
    root, desk, down, db, _ = pc
    shutil.copy2(desk / "Sem3" / "trip.jpg", down / "IMG_2041.jpg")
    index_roots(db, [str(root)])
    s = session_for(db)
    searcher = s.searcher
    fid = searcher.id_for_path(str(desk / "Sem3" / "trip.jpg"))
    out = searcher.find_similar(fid)
    assert [r.name for r in out.groups["Exact copies"]] == ["IMG_2041.jpg"]


def test_exclude_list_is_respected(pc):
    root, desk, _, db, _ = pc
    dbm.set_excludes(db, [str(desk / "Sem3")])
    stats = index_roots(db, [str(root)])
    assert stats.removed == 3
    assert db.execute("SELECT COUNT(*) FROM files WHERE path LIKE '%Sem3%'").fetchone()[0] == 0


@pytest.mark.parametrize("text, known, phrase, field", [
    ("what did i add to my desktop today", "desktop", "", "arrived"),
    ("the pdf i downloaded yesterday", "", "", "arrived"),
    ("lab manual in my dbms lab folder", "", "dbms lab", "modified"),
    ("resume on desktop", "desktop", "", "modified"),
    ("photos from downloads", "downloads", "", "modified"),
    ("videos on a drive", "", "A:", "modified"),
])
def test_place_phrases(text, known, phrase, field):
    pq = parse_query(text, datetime(2026, 12, 26, 15))
    assert (pq.known_folder, pq.folder_phrase, pq.time_field) == (known, phrase, field)


def test_watcher_picks_up_a_new_file(pc, monkeypatch):
    pytest.importorskip("watchdog")
    from deskfind.watch import InstanceLock, Watcher

    monkeypatch.setenv("DESKFIND_EMBEDDER", "hashing")      # the worker process must not load a model
    root, desk, _, db, _ = pc
    db_path = Path(db.execute("PRAGMA database_list").fetchone()[2])
    seen = []
    w = Watcher(db_path, quiet_seconds=0.5, idle_minutes=0.05, report=lambda st: seen.extend(st.events))
    w.start()
    try:
        deadline = time.time() + 60
        while time.time() < deadline and w.worker.last_used == 0:
            time.sleep(0.2)                                # initial catch-up scan in the worker
        assert InstanceLock(db_path).holder_pid() == os.getpid()
        assert not InstanceLock(db_path).acquire()         # a second watcher is refused
        (desk / "dropped here.txt").write_text("hello from the watcher test")
        deadline = time.time() + 30
        while time.time() < deadline and not any(a == "added" for a, *_ in seen):
            time.sleep(0.2)
        deadline = time.time() + 30
        while time.time() < deadline and w.worker.proc is not None:
            time.sleep(0.2)                                # idle worker exits, memory returned
        assert w.worker.proc is None
    finally:
        w.stop()
    assert any(a == "added" and p.endswith("dropped here.txt") for a, p, _ in seen)
    assert InstanceLock(db_path).holder_pid() is None


@pytest.mark.skipif(os.name != "nt", reason="Windows registry")
def test_autostart_registry_round_trip(tmp_path):
    from deskfind.watch import autostart_command, autostart_get, autostart_remove, autostart_set

    key, value = r"Software\deskfind-tests", "watcher"              # never the real Run key
    cmd = autostart_command(tmp_path / "index.db")
    assert "pythonw.exe" in cmd.lower() and "'--background'" in cmd
    try:
        autostart_set(cmd, key, value)
        assert autostart_get(key, value) == cmd
        assert autostart_remove(key, value) and autostart_get(key, value) is None
    finally:
        import winreg
        autostart_remove(key, value)
        try:
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key)
        except OSError:
            pass


def test_installed_programs_are_name_only(pc):
    root, desk, down, db, _ = pc
    app = down / "SomeApp"
    (app / "resources").mkdir(parents=True)
    for n in ["SomeApp.exe", "a.dll", "b.dll", "c.dll"]:
        (app / n).write_bytes(b"MZ")
    (app / "resources" / "readme.txt").write_text("internal application strings")
    index_roots(db, [str(root)])
    assert db.execute("SELECT tier, status FROM files WHERE name = 'readme.txt'").fetchone() == ("name", "program")
    (app / "resources" / "more.txt").write_text("new internal strings")      # a watcher-style rescan
    index_roots(db, [str(root)], only=[str(app / "resources")])
    assert db.execute("SELECT tier FROM files WHERE name = 'more.txt'").fetchone() == ("name",)


def test_move_seen_by_a_partial_rescan_of_only_the_destination(pc):
    root, desk, down, db, _ = pc
    src = desk / "todo.txt"
    fid = db.execute("SELECT id FROM files WHERE name = 'todo.txt'").fetchone()[0]
    shutil.move(src, down / "todo.txt")
    stats = index_roots(db, [str(root)], only=[str(down)])     # the watcher saw only Downloads
    assert (stats.moved, stats.new) == (1, 0)
    assert db.execute("SELECT id FROM files WHERE name = 'todo.txt'").fetchone()[0] == fid


def test_folder_rename_moves_its_files(pc):
    root, desk, _, db, _ = pc
    (desk / "Sem3").rename(desk / "Semester 3")
    stats = index_roots(db, [str(root)], only=[str(desk)])
    assert stats.moved == 3 and stats.new == 0 and stats.removed == 0
    s = session_for(db)
    reply = s.handle("dbms in my semester 3 folder")
    assert reply.outcome.results[0].name == "lab_manual_exp6.txt"
    assert db.execute("SELECT COUNT(*) FROM folders WHERE name = 'Sem3'").fetchone()[0] == 0


@pytest.mark.parametrize("text, topic, type_label", [
    ("docker notes on building images", "docker notes building images", ""),
    ("docker images", "docker images", ""),
    ("photos on desktop", "", "image"),
    ("my videos", "", "video"),
    ("installer for python", "python", "installer"),
    ("latest python notebook", "", "notebook"),
])
def test_type_words_inside_a_topic(text, topic, type_label):
    pq = parse_query(text, datetime(2026, 12, 26, 15))
    assert (pq.topic, pq.type_label) == (topic, type_label)


def test_starts_without_a_console(tmp_path):
    """pythonw at login has no stdout/stderr: importing deskfind used to crash there, silently."""
    import subprocess
    import sys

    marker = tmp_path / "ok.txt"
    code = ("import sys; sys.stdout = sys.stderr = None; "
            "from deskfind.cli import main; from deskfind import NO_CONSOLE; "
            f"open({str(marker)!r}, 'w').write(str(NO_CONSOLE))")
    root = str(Path(__file__).resolve().parents[1])
    run = subprocess.run([sys.executable, "-c", code], cwd=root, timeout=120)
    assert run.returncode == 0 and marker.read_text() == "True"


def test_log_goes_into_a_new_index_folder(tmp_path):
    """`--db <new folder>\\index.db` used to crash: the log was opened before the folder existed."""
    import logging

    from deskfind.watch import log_to_file

    path = log_to_file(tmp_path / "not-yet" / "index.db")
    logger = logging.getLogger("deskfind")
    try:
        assert path == tmp_path / "not-yet" / "watch.log" and path.parent.is_dir()
    finally:
        for handler in [h for h in logger.handlers if getattr(h, "baseFilename", None) == str(path)]:
            logger.removeHandler(handler)
            handler.close()
