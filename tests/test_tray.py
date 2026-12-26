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
def box(app, indexed):
    _, db, _ = indexed
    opened = []
    session = Session(Searcher(db), now=NOW, opener=opened.append, revealer=opened.append)
    engine = tray.Engine(Path("unused.db"), sync=True, session_factory=lambda: session)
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
