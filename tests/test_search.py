# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Navadeep Pantulwar
import os
import types
from pathlib import Path

from deskfind import config
from deskfind.features import copy_stem
from deskfind.indexer import Item, _prepare, classify, index_roots, iter_files
from deskfind.search import Searcher
from deskfind.session import Session

from .conftest import NOW, build_index


def names(results):
    return [Path(r.path).name for r in results]


def test_every_demo_file_was_read(indexed):
    _, db, stats = indexed
    assert stats.new == 13 and stats.errors == 0
    statuses = {s for (s,) in db.execute("SELECT status FROM files")}
    assert statuses == {"ok"}


def test_last_lab_manual_in_november(session):
    reply = session.handle("find the last lab manual work i saved in nov")
    found = names(reply.outcome.results)
    # The newest November file is an ML assignment; meaning must filter before date sorts.
    assert found[0] == "DBMS_Lab_Manual_Exp6-10.pdf"
    assert "Assignment2_LinearRegression.docx" not in found
    assert "OS_Lab_Manual.pdf" in found                       # older lab manual, same month
    assert [Path(p).parent.name for p in reply.outcome.results[0].copies] == ["Downloads"]


def test_similar_copies_of_it(session):
    session.handle("find the last lab manual work i saved in nov")
    reply = session.handle("find similar copies of it")
    groups = {g: names(items) for g, items in reply.similar.groups.items()}
    assert reply.similar.target.name == "DBMS_Lab_Manual_Exp6-10.pdf"
    assert groups["Exact copies"] == ["DBMS_Lab_Manual_Exp6-10 (1).pdf"]
    assert groups["Same content (other format or name)"] == ["DBMS_Lab_Manual_Exp6-10.docx"]
    assert set(groups["Edited versions"]) == {"lab manual final.docx", "Classmate_DBMS_Exp6-10.docx"}
    assert "Assignment2_LinearRegression.docx" not in sum(groups.values(), [])


def test_numbers_refer_to_the_list_just_shown(session):
    session.handle("find the last lab manual work i saved in nov")
    session.handle("find similar copies of it")
    session.handle("open 3")                                  # first edited version
    assert Path(session.opened[-1]).name in {"lab manual final.docx", "Classmate_DBMS_Exp6-10.docx"}
    reply = session.handle("open 99")
    assert "no result #99" in reply.text


def test_refine_previous_search(session):
    session.handle("find the last lab manual work i saved in nov")
    reply = session.handle("only pdfs")
    assert all(r.ext == ".pdf" for r in reply.outcome.results)
    assert reply.query.date_label == "in November 2026" and reply.query.topic == "lab manual"


def test_describe_then_act(session):
    session.handle("show my os lab manual in folder")
    assert Path(session.opened[-1]).name == "OS_Lab_Manual.pdf"


def test_date_only_query_lists_newest_first(session):
    reply = session.handle("what did i save in nov")
    times = [r.modified for r in reply.outcome.results]
    assert times == sorted(times, reverse=True)
    assert names(reply.outcome.results)[0] == "app.py"


def test_wrong_date_points_to_closest_match(session):
    reply = session.handle("lab manual from 2019")
    assert reply.kind == "results" and reply.outcome.results == []
    assert "lab manual" in reply.outcome.outside[0].name.lower().replace("_", " ")
    session.handle("open 1")                                  # the hint is actionable
    assert session.opened[-1] == reply.outcome.outside[0].path


def test_tool_folders_are_skipped(tmp_path):
    for rel in ["ArduinoData/packages/avr/io.h", "Virtual Machines/kali/vmware.log",
                "node_modules/x/index.js", "Labs/report.txt"]:
        f = tmp_path / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("text")
    assert [p.name for p in iter_files(tmp_path)] == ["report.txt"]


def test_incremental_reindex(tmp_path):
    corpus, db, _ = build_index(tmp_path)
    root = str(corpus.resolve())
    assert index_roots(db, [root]).unchanged == 13

    notes = corpus / "Sem3" / "ML" / "notes_gradient_descent.md"
    notes.write_text(notes.read_text() + "\n- Learning rate schedules decay the step size.\n")
    (corpus / "Desktop" / "lab manual final.docx").unlink()
    stats = index_roots(db, [root])
    assert (stats.updated, stats.removed, stats.unchanged) == (1, 1, 11)

    s = Session(Searcher(db), now=NOW, opener=lambda p: None)
    reply = s.handle("learning rate schedules")
    assert names(reply.outcome.results)[0] == "notes_gradient_descent.md"


def test_missing_root_keeps_entries(tmp_path):
    corpus, db, _ = build_index(tmp_path)
    stats = index_roots(db, [str(tmp_path / "unplugged-drive")])
    assert stats.missing_roots and db.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 13


def test_cloud_only_files_are_not_downloaded(tmp_path):
    f = tmp_path / "OneDrive lab manual.pdf"
    f.write_bytes(b"%PDF-1.4 placeholder")
    st = types.SimpleNamespace(st_size=10, st_mtime=1.0, st_ctime=1.0, st_birthtime=1.0,
                               st_file_attributes=config.FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS)
    tier, status = classify(f.name, ".pdf", st, set())
    item = Item(str(f), f.name, ".pdf", st, folder_id=1, tier=tier, status=status)
    rec, card, pieces, text = _prepare(item, str(tmp_path), None, include_arrived=True)
    assert rec["status"] == "cloud" and rec["byte_hash"] is None and text == ""
    assert "lab manual" in card.lower()                      # still findable by name


def test_copy_stem():
    assert copy_stem("DBMS_Lab_Manual (1)") == "dbms lab manual"
    assert copy_stem("Copy of lab-manual_final_v2") == "lab manual"
    assert copy_stem("lab manual - Copy") == "lab manual"
