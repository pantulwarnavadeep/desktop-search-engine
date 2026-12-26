# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Navadeep Pantulwar
"""Looking inside files: every page read, the right file and page found, the cache, the session,
the command line, and the search box (+ button, tags, Ctrl+F, Esc/Backspace, dropping files)."""
import os
import threading
from pathlib import Path

import numpy as np
import pytest

from datetime import datetime
from deskfind import config, db as dbm, inside, ocr
from deskfind.inside import Page, find_in, look_inside, match_page, terms
from deskfind.search import Searcher
from deskfind.session import Session, inside_phrase

NOW = datetime(2026, 12, 26, 15, 0)                     # same "today" as conftest


def make_pdf(path: Path, pages: list[str]) -> Path:
    import pymupdf

    doc = pymupdf.open()
    for body in pages:
        doc.new_page().insert_text((72, 100), body, fontsize=12)
    doc.save(path)
    return path


def make_scan(path: Path, lines: list[str]) -> Path:
    """An image-only PDF page (like a phone scan) with printed text on it."""
    import pymupdf

    page = pymupdf.open().new_page()
    for i, line in enumerate(lines):
        page.insert_text((72, 120 + 50 * i), line, fontsize=24)
    pix = page.get_pixmap(dpi=200)
    doc = pymupdf.open()
    doc.new_page(width=page.rect.width, height=page.rect.height).insert_image(page.rect, pixmap=pix)
    doc.save(path)
    return path


@pytest.fixture
def files(tmp_path):
    folder = tmp_path / "manuals"
    folder.mkdir()
    a = make_pdf(folder / "DBMS_Manual.pdf", ["Experiment 1: SQL basics and inserting rows.",
                                               "Experiment 2: joins and views on the library database.",
                                               "Experiment 3: draw the ER diagram of the library, then 3NF normalization.",
                                               "Experiment 4: triggers and stored procedures."])
    b = make_pdf(folder / "OS_Manual.pdf", ["Experiment 1: FCFS scheduling.", "Experiment 2: round robin, quantum 4 ms."])
    return folder, [str(a), str(b)]


@pytest.fixture
def db(tmp_path):
    connection = dbm.connect(tmp_path / "index.db")
    yield connection
    connection.close()


# --- matching ---------------------------------------------------------------------------------------
def test_the_exact_phrase_wins_and_says_which_page(files, db):
    _, paths = files
    out = look_inside(db, paths, "ER diagram")
    assert [(Path(h.path).name, h.page, h.kind) for h in out.hits] == [("DBMS_Manual.pdf", "p. 3", "exact")]
    assert "<b>ER diagram</b>" in out.hits[0].snippet
    assert out.looked == 2 and out.read == 2 and not out.skipped


def test_all_the_words_on_one_page_count_but_not_spread_over_pages(files, db):
    _, paths = files
    hit = look_inside(db, paths, "library normalization").hits[0]
    assert (hit.page, hit.kind) == ("p. 3", "words")
    assert not look_inside(db, paths, "FCFS triggers").hits         # different files: no page has both


def test_a_close_spelling_is_found_and_bolded():
    kind, score, start, end = match_page("then 3NF normalization of the schema", "normalisation", ["normalisation"])
    assert kind == "close" and score > 1.8
    hit = find_in([("a.pdf", [Page("p. 1", "then 3NF normalization of the schema", "text")])], "normalisation")[0]
    assert "<b>normalization</b>" in hit.snippet


def test_plural_and_filler_words_do_not_get_in_the_way():
    assert terms("the one that mentions ER diagrams") == ["er", "diagrams"]
    assert match_page("draw the ER diagram", "ER diagrams", terms("ER diagrams"))[0] == "words"


def test_more_matching_pages_rank_a_file_higher():
    pages_a = [Page(f"p. {i}", "triggers here", "text") for i in range(1, 4)]
    pages_b = [Page("p. 1", "one trigger here", "text")]
    hits = find_in([("b.pdf", pages_b), ("a.pdf", pages_a)], "trigger")
    assert [Path(h.path).name for h in hits] == ["a.pdf", "b.pdf"] and hits[0].pages == 3


class TopicEmbedder:
    """Meaning by hand: 'fish' and 'aquarium' mean the same here, nothing else does."""

    def encode(self, texts):
        return np.array([[1.0, 0.0] if ("fish" in t.lower() or "aquarium" in t.lower()) else [0.0, 1.0]
                         for t in texts], dtype=np.float32)


def test_when_no_page_has_the_words_the_closest_in_meaning_is_labelled_so():
    pages = [("tank.pdf", [Page("p. 2", "Weekly aquarium water checks", "text")]),
             ("other.pdf", [Page("p. 1", "Tax forms", "text")])]
    hits = find_in(pages, "fish", embedder=TopicEmbedder())
    assert [(h.path, h.kind) for h in hits] == [("tank.pdf", "meaning")]


def test_snippets_are_safe_html():
    hit = find_in([("a.txt", [Page("lines 1-1", "if a < b and <script> runs", "text")])], "script")[0]
    assert "&lt;<b>script</b>&gt;" in hit.snippet and "<script>" not in hit.snippet


# --- reading ----------------------------------------------------------------------------------------
def test_asking_again_uses_the_cache_and_a_changed_file_is_read_afresh(files, db):
    _, paths = files
    look_inside(db, paths, "triggers")
    again = look_inside(db, paths, "round robin")
    assert again.read == 0 and Path(again.hits[0].path).name == "OS_Manual.pdf"
    make_pdf(Path(paths[1]), ["Experiment 1: FCFS scheduling.", "Experiment 2: shortest job first."])
    changed = look_inside(db, paths, "shortest job first")
    assert changed.read == 1 and changed.hits[0].page == "p. 2"


def test_pictures_and_scans_are_read_with_windows_ocr(tmp_path, db):
    if not ocr.windows_available():
        pytest.skip("Windows OCR is not available here")
    scan = make_scan(tmp_path / "scan_0042.pdf", ["Hydrology field report", "Zebrafish tank water quality"])
    out = look_inside(db, [str(scan)], "zebrafish tank")
    assert out.hits and out.hits[0].page == "p. 1" and not out.handwriting


def test_handwriting_is_read_only_when_asked(tmp_path, db, monkeypatch):
    """A page OCR can't read (looks handwritten) is reported; asked to, the vision model reads it."""
    scan = make_scan(tmp_path / "notes.pdf", ["xq zzv kkwp"])         # OCR gives no real words
    monkeypatch.setattr(ocr, "windows_available", lambda: True)
    monkeypatch.setattr(ocr, "windows_ocr_page", lambda page: "xq zzv kkwp")
    first = look_inside(db, [str(scan)], "gradient descent")
    assert not first.hits and first.handwriting == [str(scan)]

    read = []
    monkeypatch.setattr(inside, "vision_reader",
                        lambda db: (lambda page: read.append(page.number) or "Notes on gradient descent", "vision:test"))
    second = look_inside(db, [str(scan)], "gradient descent", handwriting=True)
    assert read == [0] and second.hits and second.hits[0].page == "p. 1" and not second.handwriting
    from deskfind.features import file_sha256

    assert dbm.transcript_pages(db, file_sha256(scan)) == {0: "Notes on gradient descent"}   # the idle OCR reuses it
    assert look_inside(db, [str(scan)], "gradient").read == 0                                 # and so does the cache


def test_office_files_are_read_slide_by_slide_and_sheet_by_sheet(indexed, db):
    corpus, _, _ = indexed
    out = look_inside(db, [str(corpus / "Sem3" / "DBMS Lab" / "Joins_presentation.pptx")], "join")
    assert out.hits and out.hits[0].page.startswith("slide ")
    marks = look_inside(db, [str(corpus / "Sem3" / "internal_marks.xlsx")], "DBMS")
    assert marks.hits and marks.hits[0].page.startswith("sheet ")
    word = look_inside(db, [str(corpus / "Sem3" / "DBMS Lab" / "DBMS_Lab_Manual_Exp6-10.docx")], "trigger")
    assert word.hits and word.hits[0].page == "part 1"


def test_missing_online_only_and_unreadable_files_are_skipped_with_a_reason(files, db, tmp_path, monkeypatch):
    _, paths = files
    odd = tmp_path / "movie.mkv"
    odd.write_bytes(b"\0" * 10)
    out = look_inside(db, paths + [str(tmp_path / "gone.pdf"), str(odd)], "triggers")
    reasons = dict((Path(p).name, why) for p, why in out.skipped)
    assert reasons == {"gone.pdf": "no longer there", "movie.mkv": "a kind of file deskfind can't read"}
    monkeypatch.setattr(config, "CLOUD_ATTRS", 0xFFFFFFFF)          # every file looks online-only
    if os.name == "nt":
        cloud = look_inside(db, paths, "triggers")
        assert not cloud.hits and all("online-only" in why for _, why in cloud.skipped)


def test_stopping_part_way(files, db):
    _, paths = files
    stop = threading.Event()
    stop.set()
    with pytest.raises(inside.Cancelled):
        look_inside(db, paths, "triggers", cancel=stop)


def test_progress_is_reported_per_file(files, db):
    _, paths = files
    seen = []
    look_inside(db, paths, "triggers", progress=lambda done, total, name, detail: seen.append((done, total, name)))
    assert (0, 2, "DBMS_Manual.pdf") in seen and (1, 2, "OS_Manual.pdf") in seen and seen[-1][:2] == (2, 2)


# --- the conversation --------------------------------------------------------------------------------
@pytest.mark.parametrize("text, phrase", [
    ("the one that mentions ER diagram", "ER diagram"),
    ("which one has stored procedures?", "stored procedures"),
    ("Which of them talks about normalization", "normalization"),
    ("the file with the ER diagram in it", "the ER diagram"),
    ("inside: round robin", "round robin"),
    ("look inside for 'joins'", "joins"),
    ("containing triggers", "triggers"),
    ("find the last lab manual I saved in nov", None),
    ("show me pdfs about hydrology", None),
])
def test_asking_to_look_inside_in_plain_words(text, phrase):
    assert inside_phrase(text) == phrase


def test_search_then_the_one_that_mentions_then_back(indexed):
    _, db, _ = indexed
    opened = []
    s = Session(Searcher(db), now=NOW, opener=opened.append)
    first = s.handle("lab manuals")
    assert first.kind == "results" and len(s.results) > 1
    reply = s.handle("the one that mentions round robin")
    assert reply.kind == "inside" and [r.name for r in reply.items] == ["OS_Lab_Manual.pdf"]
    s.handle("open 1")
    assert [Path(p).name for p in opened] == ["OS_Lab_Manual.pdf"]
    back = s.handle("back")
    assert back is first and len(s.results) == len(first.outcome.results)
    assert s.handle("back").text == "Nothing to go back to."


def test_looking_inside_narrows_step_by_step(indexed):
    _, db, _ = indexed
    s = Session(Searcher(db), now=NOW)
    s.handle("dbms lab manual")
    wide = s.handle("which one has trigger")
    narrow = s.handle("which one has salary")
    assert narrow.inside.looked == len(wide.items) and set(r.path for r in narrow.items) <= set(r.path for r in wide.items)


def test_a_new_search_starts_over(indexed):
    _, db, _ = indexed
    s = Session(Searcher(db), now=NOW)
    s.handle("dbms lab manual")
    s.handle("which one has trigger")
    s.handle("os lab manual")
    assert s.pool is None and not s._back


def test_looking_inside_with_nothing_found_first():
    s = Session(Searcher(dbm.connect(":memory:")), now=NOW)
    assert s.inside("anything").text.startswith("Search for something first")


def test_search_in_a_chosen_folder_only(indexed):
    corpus, db, _ = indexed
    s = Session(Searcher(db), now=NOW)
    folder = str((corpus / "Sem3" / "OS Lab").resolve())
    reply = s.handle("lab manual", folder=folder)
    assert reply.kind == "results" and {r.name for r in reply.outcome.results} == {"OS_Lab_Manual.pdf"}
    assert "OS Lab" in reply.query.folder_label
    unknown = s.handle("lab manual", folder=str(corpus.parent))       # not indexed: nothing, and says so
    assert not unknown.outcome.results and any("not indexed" in n for n in unknown.query.notes)


def test_files_that_are_not_indexed_can_be_looked_into(files, indexed):
    _, db, _ = indexed
    _, paths = files
    s = Session(Searcher(db), now=NOW)
    reply = s.inside("stored procedures", paths)
    assert [r.name for r in reply.items] == ["DBMS_Manual.pdf"] and reply.items[0].id == 0
    assert "not indexed" in s.handle("similar to 1").text


# --- the command line -------------------------------------------------------------------------------
def test_cli_inside_and_ask_in_a_new_folder(tmp_path, files, capsys):
    from deskfind.cli import main

    folder, _ = files
    db = tmp_path / "cli.db"
    assert main(["--db", str(db), "inside", "ER diagram", str(folder)]) == 0
    out = capsys.readouterr().out
    assert "DBMS_Manual.pdf" in out and "p. 3" in out and "skipped" not in out
    assert main(["--db", str(db), "ask", "--in", str(folder), "manual"]) == 0
    out = capsys.readouterr().out
    assert "not indexed yet; reading it now" in out and "DBMS_Manual.pdf" in out
    assert str(folder.resolve()) in dbm.roots(dbm.connect(db))       # kept, and watched from now on


# --- the search box ---------------------------------------------------------------------------------
@pytest.fixture(scope="module")
def qt():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    widgets = pytest.importorskip("PySide6.QtWidgets")
    return widgets.QApplication.instance() or widgets.QApplication([])


@pytest.fixture
def box(qt, indexed, tmp_path):
    from deskfind import tray

    _, db, _ = indexed
    opened = []
    session = Session(Searcher(db), now=NOW, opener=opened.append, revealer=opened.append)
    engine = tray.Engine(tmp_path / "index.db", sync=True, session_factory=lambda: session)
    engine.db_path = Path(db.execute("PRAGMA database_list").fetchone()[2])   # the demo index
    window = tray.SearchWindow(engine, settings_path=tmp_path / "tray.ini")
    engine.start()
    window.opened = opened
    yield window
    window.close()


def settle(qt):
    for _ in range(5):
        qt.processEvents()


def names(window):
    from PySide6.QtCore import Qt

    return [Path(window.list.item(i).data(Qt.UserRole + 1)).name for i in range(window.list.count())
            if window.list.item(i).data(Qt.UserRole)]


def type_and_enter(window, qt, text):
    window.input.setText(text)
    window._enter()
    settle(qt)


def key(window, qt, k, mods=None):
    from PySide6.QtCore import QEvent, Qt
    from PySide6.QtGui import QKeyEvent
    from PySide6.QtWidgets import QApplication

    QApplication.sendEvent(window.input, QKeyEvent(QEvent.KeyPress, k, mods or Qt.NoModifier))
    settle(qt)


def test_ctrl_f_looks_inside_the_results_and_esc_goes_back(box, qt):
    from PySide6.QtCore import Qt

    type_and_enter(box, qt, "lab manuals")
    before = names(box)
    assert len(before) > 1 and box.look_btn.isVisible() is False or box.actions.isHidden() is False
    key(box, qt, Qt.Key_F, Qt.ControlModifier)
    assert [sc["kind"] for sc in box.scopes] == ["inside"] and "inside these files" in box.input.placeholderText()
    type_and_enter(box, qt, "round robin")
    assert names(box) == ["OS_Lab_Manual.pdf"] and "Looked inside" in box.info.text()
    assert box.scopes[-1]["label"].startswith("Inside ") and box.scopes[-1]["done"]
    type_and_enter(box, qt, "triggers")                            # other words, same files (not narrowed)
    assert "DBMS_Lab_Manual_Exp6-10.pdf" in names(box)
    box.show()
    key(box, qt, Qt.Key_Escape)                                   # Esc: back to the list, box stays
    assert not box.scopes and names(box) == before and box.isVisible()
    key(box, qt, Qt.Key_Escape)                                   # Esc again: hide
    assert not box.isVisible()


def test_saying_the_one_that_mentions_adds_a_tag_and_backspace_removes_it(box, qt):
    from PySide6.QtCore import Qt

    type_and_enter(box, qt, "lab manuals")
    type_and_enter(box, qt, "the one that mentions round robin")
    assert names(box) == ["OS_Lab_Manual.pdf"] and [sc["kind"] for sc in box.scopes] == ["inside"]
    box.input.clear()
    key(box, qt, Qt.Key_Backspace)
    assert not box.scopes and len(names(box)) > 1


def test_commands_still_work_while_looking_inside(box, qt):
    type_and_enter(box, qt, "lab manuals")
    box.look_inside()
    type_and_enter(box, qt, "round robin")
    type_and_enter(box, qt, "open 1")
    assert [Path(p).name for p in box.opened] == ["OS_Lab_Manual.pdf"]


def test_a_chosen_folder_limits_the_search(box, qt, indexed):
    corpus, _, _ = indexed
    box.set_folder(str(corpus / "Sem3" / "OS Lab"))
    assert [sc["label"] for sc in box.scopes] == ["OS Lab"] and "Search in OS Lab" in box.input.placeholderText()
    type_and_enter(box, qt, "lab manual")
    assert names(box) == ["OS_Lab_Manual.pdf"]
    assert box.recent_folders()[0].endswith("OS Lab")             # offered again in the + menu
    box._fill_plus_menu()
    labels = [a.text() for a in box.plus_menu.actions()]
    assert labels[0].startswith("Search in a folder") and any("OS Lab" in t for t in labels)


def test_a_folder_that_is_not_indexed_is_read_first(box, qt, tmp_path):
    new = tmp_path / "usb"
    new.mkdir()
    asked = []
    box.index_folder.connect(asked.append)
    box.set_folder(str(new))
    assert asked == [str(new.resolve())] and "Reading usb first" in box.footer.text()


def test_dropping_files_looks_inside_them(box, qt, files):
    from PySide6.QtCore import QMimeData, QPointF, Qt, QUrl
    from PySide6.QtGui import QDropEvent

    folder, paths = files
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(p) for p in paths])
    box.dropEvent(QDropEvent(QPointF(10, 10), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier))
    assert box.scopes[0]["kind"] == "files" and box.scopes[0]["label"] == "2 files"
    type_and_enter(box, qt, "stored procedures")
    assert names(box) == ["DBMS_Manual.pdf"]
    one = QMimeData()
    one.setUrls([QUrl.fromLocalFile(str(folder))])
    box.dropEvent(QDropEvent(QPointF(10, 10), Qt.CopyAction, one, Qt.LeftButton, Qt.NoModifier))
    assert box.scopes[0]["kind"] == "folder"                     # one folder: search in it


def test_handwriting_button_appears_only_when_there_is_unread_handwriting(box, qt, tmp_path, monkeypatch):
    scan = make_scan(tmp_path / "notes.pdf", ["xq zzv"])
    monkeypatch.setattr(ocr, "windows_available", lambda: True)
    monkeypatch.setattr(ocr, "windows_ocr_page", lambda page: "xq zzv")
    box.set_files([str(scan)])
    type_and_enter(box, qt, "gradient descent")
    assert not box.hand_btn.isHidden() and "Also read handwriting in 1 file" in box.hand_btn.text()
    monkeypatch.setattr(inside, "vision_reader", lambda db: (lambda page: "gradient descent notes", "vision:test"))
    box.read_handwriting()
    settle(qt)
    assert names(box) == ["notes.pdf"] and box.hand_btn.isHidden()
