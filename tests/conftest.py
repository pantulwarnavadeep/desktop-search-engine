# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Navadeep Pantulwar
from datetime import datetime

import pytest

from deskfind import db as dbm
from deskfind.demo import make_demo_corpus
from deskfind.embedder import HashingEmbedder, set_embedder
from deskfind.indexer import index_roots
from deskfind.search import Searcher
from deskfind.session import Session

NOW = datetime(2026, 12, 26, 15, 0)       # "in nov" -> November 2026


@pytest.fixture(scope="session", autouse=True)
def offline_embedder():
    """Tests never download a model: words-only hashing vectors are enough to check the logic."""
    set_embedder(HashingEmbedder())
    yield


def build_index(tmp_path):
    corpus = tmp_path / "corpus"
    make_demo_corpus(corpus, year=2026)
    db = dbm.connect(tmp_path / "index.db")
    root = str(corpus.resolve())
    dbm.add_root(db, root)
    stats = index_roots(db, [root])
    return corpus, db, stats


@pytest.fixture(scope="session")
def indexed(tmp_path_factory):
    return build_index(tmp_path_factory.mktemp("demo"))


@pytest.fixture()
def session(indexed):
    _, db, _ = indexed
    opened = []
    s = Session(Searcher(db), now=NOW, opener=opened.append, revealer=opened.append)
    s.opened = opened
    return s
