# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Navadeep Pantulwar
"""The desktop app's search box, driven like a user would, on the demo folder (no screen needed)."""
import os
from datetime import datetime
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
QtWidgets = pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtCore import Qt  # noqa: E402

from deskfind import tray  # noqa: E402
from deskfind.search import Searcher  # noqa: E402
from deskfind.session import Session  # noqa: E402
from deskfind.watch import autostart_command  # noqa: E402

NOW = datetime(2026, 12, 26, 15, 0)                     # same "today" as conftest: "in nov" = Nov 2026


@pytest.fixture(scope="module")
def app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


@pytest.fixture
def box(app, indexed, tmp_path):
    _, db, _ = indexed
    opened = []
    session = Session(Searcher(db), now=NOW, opener=opened.append, revealer=opened.append)
    engine = tray.Engine(tmp_path / "index.db", sync=True, session_factory=lambda: session)   # tray.ini goes here
    window = tray.SearchWindow(engine)
    engine.start()
    window.opened = opened
    yield window
    window.close()


def settle(app):
    for _ in range(3):
        app.processEvents()


def rows(window):
    return [window.list.item(i) for i in range(window.list.count())]


def test_shortcuts_are_parsed_for_windows():
    assert tray.parse_hotkey("alt+space") == (0x1, 0x20)
    assert tray.parse_hotkey("Ctrl + Shift + F") == (0x2 | 0x4, ord("F"))
    assert tray.hotkey_label("ctrl+shift+space") == "Ctrl+Shift+Space"
    for bad in ("space", "alt+", "alt+nope", "alt+a+b"):
        with pytest.raises(ValueError):
            tray.parse_hotkey(bad)


def test_type_enter_shows_results_and_enter_again_opens_the_top_one(app, box):
    box.input.setText("find the last lab manual work i saved in nov")
    box._enter()
    settle(app)
    files = [r for r in rows(box) if r.data(Qt.UserRole)]
    assert files and box.list.currentItem() is files[0]
    assert Path(files[0].data(Qt.UserRole + 1)).name == "DBMS_Lab_Manual_Exp6-10.pdf"
    assert "Understood" in box.info.text() and "files indexed" in box.footer.text()
    box.show()
    box._enter()                                                  # same text again: open the highlighted file
    settle(app)
    assert [Path(p).name for p in box.opened] == ["DBMS_Lab_Manual_Exp6-10.pdf"]
    assert not box.isVisible()                                    # gets out of the way after opening


def test_ctrl_s_finds_copies_grouped_with_headers(app, box):
    box.input.setText("find the last lab manual work i saved in nov")
    box._enter()
    settle(app)
    box.act("similar")
    settle(app)
    headers = [r.text() for r in rows(box) if not r.data(Qt.UserRole)]
    names = {Path(r.data(Qt.UserRole + 1)).name for r in rows(box) if r.data(Qt.UserRole)}
    assert any(h.startswith("Edited versions") for h in headers)
    assert {"lab manual final.docx", "Classmate_DBMS_Exp6-10.docx"} & names
    assert box.input.text() == "similar to 1"


def test_a_late_answer_to_an_old_search_is_ignored(app, box):
    box.input.setText("lab manual")
    box._enter()
    settle(app)
    before = box.list.count()
    box._pending = 999                                            # the user has typed something newer
    box.engine.ask("python notebook")
    settle(app)
    assert box.list.count() == before


def test_follow_ups_and_messages_work_in_the_box(app, box):
    box.input.setText("lab manual")
    box._enter()
    settle(app)
    box.input.setText("only pdfs")
    box._enter()
    settle(app)
    names = [Path(r.data(Qt.UserRole + 1)).name for r in rows(box) if r.data(Qt.UserRole)]
    assert names and all(n.lower().endswith(".pdf") for n in names)
    box.input.setText("help")
    box._enter()
    settle(app)
    assert not box.list.isVisible() and "only pdfs" in box.info.text()


def test_one_app_per_index_and_it_starts_at_login(tmp_path):
    a = tray._server_name(tmp_path / "Index.db")
    assert a == tray._server_name(Path(str(tmp_path / "index.db").upper()))
    cmd = autostart_command(tmp_path / "index.db", "tray")
    assert "'tray', '--background'" in cmd and "pythonw" in cmd.lower()


def test_login_entry_is_recognised_in_both_forms():
    assert tray.is_tray_command("\"pythonw.exe\" -c \"...main(['--db', 'x.db', 'tray', '--background'])\"")
    assert tray.is_tray_command('"C:\\Apps\\deskfind\\deskfind-app.exe" --db "x.db" tray --background')
    assert not tray.is_tray_command("\"pythonw.exe\" -c \"...main(['--db', 'x.db', 'watch', '--background'])\"")
    assert not tray.is_tray_command(None)


def test_first_run_choices_become_index_arguments(app, monkeypatch, tmp_path):
    from deskfind import places

    monkeypatch.setattr(places, "known_folders", lambda: {"desktop": "D1", "documents": "D2", "downloads": "D3"})
    monkeypatch.setattr(places, "fixed_drives", lambda: ["C:\\", "A:\\"])
    d = tray.SetupDialog(first_run=True)
    assert d.home_btn.isChecked() and d.index_args() == ["D1", "D2", "D3"]
    assert "C:, A:" in d.pc_btn.text()
    d.pc_btn.setChecked(True)
    assert d.index_args() == ["--pc"]
    d.folders.addItem(str(tmp_path))
    d.pick_btn.setChecked(True)
    assert d.index_args() == [str(tmp_path)]
    assert not tray.SetupDialog(first_run=False).start_at_login.isVisibleTo(d)


def test_index_job_reads_a_folder_and_reports_progress(app, tmp_path, monkeypatch):
    from deskfind import db as dbm
    from deskfind.demo import make_demo_corpus

    monkeypatch.setenv("DESKFIND_EMBEDDER", "hashing")            # the child process stays offline
    corpus = tmp_path / "corpus"
    make_demo_corpus(corpus, year=2026)
    job = tray.IndexJob(tmp_path / "index.db", [str(corpus)])
    seen, finished = [], []
    job.progress.connect(seen.append, Qt.DirectConnection)
    job.done.connect(lambda ok, out: finished.append((ok, out)), Qt.DirectConnection)
    job._run()                                                    # in this thread, for the test
    assert finished and finished[0][0], finished
    assert seen and seen[-1] > 10
    db = dbm.connect(tmp_path / "index.db")
    assert dbm.roots(db) == [str(corpus.resolve())]
    assert db.execute("SELECT COUNT(*) FROM files").fetchone()[0] == seen[-1]


# --- moving the box ----------------------------------------------------------------------------
def drag(window, start, end):
    """Press at `start`, move to `end`, release: global screen points, like a real mouse."""
    from PySide6.QtCore import QEvent, QPointF
    from PySide6.QtGui import QMouseEvent

    def send(kind, point, button, buttons):
        local = QPointF(window.mapFromGlobal(point))
        QtWidgets.QApplication.sendEvent(window, QMouseEvent(kind, local, QPointF(point), button, buttons,
                                                             Qt.NoModifier))

    send(QEvent.MouseButtonPress, start, Qt.LeftButton, Qt.LeftButton)
    if end != start:
        send(QEvent.MouseMove, end, Qt.NoButton, Qt.LeftButton)
    send(QEvent.MouseButtonRelease, end, Qt.LeftButton, Qt.NoButton)


def test_the_box_can_be_dragged_and_opens_there_next_time(app, box):
    from PySide6.QtCore import QPoint

    box.summon()
    settle(app)
    start = box.pos()
    grab = start + QPoint(20, 8)                                  # on the top edge, above the text box
    assert box.childAt(QPoint(20, 8)) in (None, box.findChild(QtWidgets.QFrame, "panel"))
    drag(box, grab, grab + QPoint(-15, 60))
    assert box.pos() == start + QPoint(-15, 60)
    box.hide()
    box.summon()                                                  # reopens where it was left
    assert box.pos() == start + QPoint(-15, 60)

    again = tray.SearchWindow(box.engine)                         # and after a restart (same tray.ini)
    try:
        again.summon()
        assert again.pos() == start + QPoint(-15, 60)
    finally:
        again.close()


def test_text_lines_move_the_box_but_a_plain_click_changes_nothing(app, box):
    from PySide6.QtCore import QPoint

    box.summon()
    settle(app)
    footer = box.footer.geometry().center()
    footer = box.footer.parentWidget().mapTo(box, footer)
    assert box.childAt(footer) is not box.footer                  # presses on it reach the window
    assert box.childAt(box.input.geometry().center()) is not None   # typing area is not a handle
    where = box.pos()
    drag(box, box.mapToGlobal(QPoint(20, 8)), box.mapToGlobal(QPoint(20, 8)))
    assert box.pos() == where and box.saved_spot() is None


def test_double_click_puts_it_back_in_the_middle(app, box):
    from PySide6.QtCore import QEvent, QPointF
    from PySide6.QtGui import QMouseEvent

    box.summon()
    settle(app)
    middle = box.pos()
    grab = box.mapToGlobal(box.rect().topLeft()) + (box.rect().topRight() - box.rect().topLeft()) / 2
    grab.setY(grab.y() + 6)
    drag(box, grab, grab + type(grab)(-30, 80))
    assert box.pos() != middle and box.saved_spot() is not None
    point = box.mapToGlobal(type(grab)(20, 6))
    QtWidgets.QApplication.sendEvent(box, QMouseEvent(QEvent.MouseButtonDblClick, QPointF(box.mapFromGlobal(point)),
                                                      QPointF(point), Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
    assert box.pos() == middle and box.saved_spot() is None


def test_results_never_run_off_the_bottom_of_the_screen(app, box):
    from PySide6.QtCore import QPoint

    box.summon()
    settle(app)
    area = box.screen().availableGeometry()
    grab = box.mapToGlobal(QPoint(20, 8))
    drag(box, grab, grab + QPoint(0, area.bottom() - box.y() - 40))   # dropped near the bottom edge
    assert box.geometry().bottom() <= area.bottom()
    box.input.setText("find the last lab manual work i saved in nov")
    box._enter()
    settle(app)
    assert box.list.isVisible() and box.height() > 200            # results made it taller...
    assert area.contains(box.geometry())                          # ...and it moved up to stay on screen
