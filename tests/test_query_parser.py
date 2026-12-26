# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Navadeep Pantulwar
import io
import json
from datetime import datetime

import pytest

from deskfind import query_parser
from deskfind.query_parser import llm_parse, parse_query, understand

NOW = datetime(2026, 12, 26, 15, 0)


def day(ts):
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d") if ts else None


@pytest.mark.parametrize("query, action, topic, start, end, sort", [
    ("find the last lab manual work i saved in nov", "find", "lab manual", "2026-11-01", "2026-12-01", "newest"),
    ("find similar copies of it", "similar", "", None, None, "relevance"),
    ("find files similar to my dbms lab manual", "similar", "dbms lab manual", None, None, "relevance"),
    ("ml assignment between oct and nov", "find", "ml assignment", "2026-10-01", "2026-12-01", "relevance"),
    ("resume from march 2025", "find", "resume", "2025-03-01", "2025-04-01", "relevance"),
    ("what did i save last month", "find", "", "2026-11-01", "2026-12-01", "relevance"),
    ("the lab manual i saved last week", "find", "lab manual", "2026-12-14", "2026-12-21", "relevance"),
    ("notes from 3 days ago", "find", "notes", "2026-12-23", "2026-12-24", "relevance"),
    ("oldest lab manual", "find", "lab manual", None, None, "oldest"),
    ("lab records after sep", "find", "lab records", "2026-10-01", None, "relevance"),
    ("report before nov 2025", "find", "report", None, "2025-11-01", "relevance"),
    ("i may have saved it yesterday", "find", "", "2026-12-25", "2026-12-26", "relevance"),
])
def test_parse(query, action, topic, start, end, sort):
    pq = parse_query(query, NOW)
    assert (pq.action, pq.topic, day(pq.date_from), day(pq.date_to), pq.sort) == (action, topic, start, end, sort)


def test_month_without_year_means_most_recent_one():
    assert day(parse_query("lab manual in nov", datetime(2026, 3, 1)).date_from) == "2025-11-01"
    assert day(parse_query("lab manual in dec", datetime(2026, 12, 2)).date_from) == "2026-12-01"


def test_may_is_only_a_month_when_it_looks_like_one():
    assert parse_query("I may need the dbms file", NOW).date_from is None
    assert day(parse_query("dbms file from may", NOW).date_from) == "2026-05-01"


@pytest.mark.parametrize("query, label, ext", [
    ("only pdfs", "pdf", ".pdf"),
    ("latest python notebook", "notebook", ".ipynb"),
    ("find my DBMS_Lab_Manual.docx", "word", ".docx"),
    ("joins slides", "slides", ".pptx"),
])
def test_file_types(query, label, ext):
    pq = parse_query(query, NOW)
    assert pq.type_label == label and ext in pq.exts


def test_type_words_do_not_pollute_topic():
    assert parse_query("latest python notebook", NOW).topic == ""
    assert parse_query("find my DBMS_Lab_Manual.docx", NOW).topic == "dbms lab manual"


def test_refine_and_commands():
    assert parse_query("only pdfs", NOW).action == "refine"
    assert parse_query("more", NOW).action == "more"
    assert parse_query("quit", NOW).action == "quit"
    o = parse_query("open 2", NOW)
    assert (o.action, o.target) == ("open", 2)
    o = parse_query("open the second one", NOW)
    assert (o.action, o.target) == ("open", 2)
    s = parse_query("similar to #3", NOW)
    assert (s.action, s.target) == ("similar", 3)
    r = parse_query("show it in folder", NOW)
    assert (r.action, r.target, r.topic) == ("reveal", None, "")
    r = parse_query("where is my os lab manual", NOW)
    assert (r.action, r.topic) == ("reveal", "os lab manual")


def test_numbers_inside_a_topic_are_not_targets():
    pq = parse_query("files similar to dbms lab manual exp 6", NOW)
    assert pq.target is None and pq.topic == "dbms lab manual exp 6"


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_llm_parse_reads_ollama_json(monkeypatch):
    content = {"topic": "dbms lab manual", "date_from": "2026-11-01", "date_to": "2026-12-01",
               "sort": "newest", "file_type": "pdf"}
    payload = json.dumps({"message": {"content": json.dumps(content)}}).encode()
    monkeypatch.setattr(query_parser.urllib.request, "urlopen", lambda req, timeout: FakeResponse(payload))
    pq = llm_parse("the dbms manual pdf i finished before the exam", NOW)
    assert pq.topic == "dbms lab manual" and pq.sort == "newest" and pq.exts == {".pdf"}
    assert day(pq.date_from) == "2026-11-01" and day(pq.date_to) == "2026-12-01"


def test_understand_falls_back_to_rules_without_ollama(monkeypatch):
    def refuse(req, timeout):
        raise OSError("connection refused")
    monkeypatch.setattr(query_parser.urllib.request, "urlopen", refuse)
    pq = understand("find the last lab manual i saved in nov", NOW, use_llm=True)
    assert pq.source == "rules" and pq.topic == "lab manual" and pq.notes
