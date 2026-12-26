# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Navadeep Pantulwar
"""Understand a request like "find the last lab manual I saved in nov".

Output is a ParsedQuery: what to do (find / similar / open ...), the topic,
a date window, the sort order and file-type filters.

Rules run first: instant, offline, predictable. An optional local LLM
(Ollama) can handle phrasing the rules miss ("before my DBMS exam").
"""
from __future__ import annotations

import calendar
import json
import re
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from . import config


@dataclass
class ParsedQuery:
    raw: str
    action: str = "find"        # find | similar | open | reveal | more | refine | help | quit | stats
    topic: str = ""
    date_from: float | None = None
    date_to: float | None = None
    date_label: str = ""
    sort: str = "relevance"     # relevance | newest | oldest
    time_field: str = "modified"  # modified ("saved") | arrived ("added", "downloaded", "moved")
    known_folder: str = ""      # desktop | downloads | documents | pictures | music | videos | onedrive
    folder_phrase: str = ""     # "dbms lab" from "in my dbms lab folder"
    folder_ids: set[int] | None = None   # filled in by the searcher
    folder_label: str = ""
    scope_folder: str = ""      # a folder chosen in the search box (+), or `ask --in`
    exts: set[str] | None = None
    type_label: str = ""
    limit: int = 5
    target: int | None = None   # 1-based result number ("open 2"); None = current file
    source: str = "rules"
    notes: list[str] = field(default_factory=list)

    @property
    def has_filters(self) -> bool:
        return bool(self.date_from or self.date_to or self.exts or self.known_folder or self.folder_phrase)

    def describe(self) -> str:
        bits = [f"topic='{self.topic}'" if self.topic else "any topic"]
        if self.date_label:
            bits.append(f"{'added' if self.time_field == 'arrived' else 'saved'} {self.date_label}")
        elif self.time_field == "arrived":
            bits.append("by when added")
        if self.folder_label or self.known_folder or self.folder_phrase:
            bits.append(f"in {self.folder_label or self.known_folder or self.folder_phrase}")
        if self.type_label:
            bits.append(f"type={self.type_label}")
        if self.sort != "relevance":
            bits.append(f"{self.sort} first")
        return ", ".join(bits) + f"  [{self.source}]"


# --- vocabulary -------------------------------------------------------------
MONTHS: dict[str, int] = {}
for _i in range(1, 13):
    MONTHS[calendar.month_name[_i].lower()] = _i
    MONTHS[calendar.month_abbr[_i].lower()] = _i
MONTHS["sept"] = 9
MONTH_RE = "|".join(sorted(MONTHS, key=len, reverse=True))
AMBIGUOUS_MONTHS = {"may", "march", "mar"}       # also ordinary English words
YEAR_RE = r"(?:19|20)\d{2}"

ORDINALS = {
    "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5,
    "sixth": 6, "seventh": 7, "eighth": 8, "ninth": 9, "tenth": 10,
}

TYPE_PATTERNS = [
    (r"(?:\.|(?<![\w.]))pdfs?\b", "pdf"),
    (r"\bword\s+(?:files?|documents?|docs?)\b|(?:\.|(?<![\w.]))docx\b|\bms\s+word\b", "word"),
    (r"\bpower\s*points?\b|(?:\.|(?<![\w.]))pptx?\b|\bslides?\b|\bpresentations?\b|\bdecks?\b", "slides"),
    (r"\bexcel(?:\s+(?:files?|sheets?))?\b|(?:\.|(?<![\w.]))xlsx\b|\bspread\s*sheets?\b|(?:\.|(?<![\w.]))csvs?\b", "spreadsheet"),
    (r"\bjupyter(?:\s+notebooks?)?\b|(?:\.|(?<![\w.]))ipynb\b|\bnotebooks?\b", "notebook"),
    (r"\bpython\s+(?:files?|scripts?|code|programs?)\b|\.py\b|\bpy\s+files?\b", "python"),
    (r"\btext\s+files?\b|(?:\.|(?<![\w.]))txt\b", "text"),
    (r"\bcode\s+files?\b|\bsource\s+code\b|\bscripts?\b", "code"),
    (r"\bphotos?\b|\bimages?\b|\bpics?\b|\bpictures?\b|\bscreenshots?\b|(?:\.|(?<![\w.]))(?:jpe?g|png|heic)\b", "image"),
    (r"\bvideos?\b|\bmovies?\b|\bclips?\b|\brecordings?\b|(?:\.|(?<![\w.]))(?:mp4|mkv|mov)\b", "video"),
    (r"\baudio\b|\bsongs?\b|\bmusic\b|(?:\.|(?<![\w.]))(?:mp3|wav)\b", "audio"),
    (r"\bzips?\b|\barchives?\b|\bcompressed\b|(?:\.|(?<![\w.]))(?:rar|7z)\b", "archive"),
    (r"\binstallers?\b|\bsetups?\b|(?:\.|(?<![\w.]))(?:exe|msi)\b", "installer"),
]

TYPE_HINT_WORDS = {"python", "jupyter", "excel", "word", "powerpoint", "ms", "google", "adobe"}

FILLER = set("""
only just filter now but also
find search show get give fetch look locate bring list provide pull open display tell
me my mine i im i've ive we our us you your please can could would will kindly
the a an this that these those it its one ones some any all every
is was were are be been did do does done have had has there here
may might should must
about with to for on at by and or in from during of into up out
file files document documents doc docs thing things stuff work works copy version
saved save stored kept created made make wrote written write edited modified updated
downloaded worked working typed prepared added add put moved move copied pasted
dropped received got kept placed new folder folders directory
last latest recent recently newest most oldest earliest first
which what where when that
""".split())


# --- helpers ----------------------------------------------------------------
def _month_year(month: int, year: str | None, now: datetime) -> int:
    if year:
        return int(year)
    return now.year if month <= now.month else now.year - 1


def _month_range(year: int, month: int) -> tuple[datetime, datetime]:
    start = datetime(year, month, 1)
    end = datetime(year + (month == 12), month % 12 + 1, 1)
    return start, end


def _day(dt: datetime) -> datetime:
    return dt.replace(hour=0, minute=0, second=0, microsecond=0)


def _cut(text: str, match: re.Match) -> str:
    return text[: match.start()] + " " + text[match.end():]


def _set_dates(pq: ParsedQuery, start: datetime | None, end: datetime | None, label: str) -> None:
    pq.date_from = start.timestamp() if start else None
    pq.date_to = end.timestamp() if end else None
    pq.date_label = label


def _parse_dates(q: str, pq: ParsedQuery, now: datetime) -> str:
    today = _day(now)

    m = re.search(
        rf"\b(?:between|from)\s+({MONTH_RE})(?:\s+({YEAR_RE}))?\s+(?:and|to|till|until|-)\s+({MONTH_RE})(?:\s+({YEAR_RE}))?\b", q)
    if m:
        m1, m2 = MONTHS[m.group(1)], MONTHS[m.group(3)]
        y2 = _month_year(m2, m.group(4), now)
        y1 = int(m.group(2)) if m.group(2) else (y2 if m1 <= m2 else y2 - 1)
        start, _ = _month_range(y1, m1)
        _, end = _month_range(y2, m2)
        _set_dates(pq, start, end, f"between {start:%b %Y} and {datetime(y2, m2, 1):%b %Y}")
        return _cut(q, m)

    m = re.search(rf"\b(before|after|since|until|till)\s+(?:({MONTH_RE})(?:\s+({YEAR_RE}))?|({YEAR_RE}))\b", q)
    if m:
        word = m.group(1)
        if m.group(4):
            start, end = datetime(int(m.group(4)), 1, 1), datetime(int(m.group(4)) + 1, 1, 1)
            label = m.group(4)
        else:
            month = MONTHS[m.group(2)]
            start, end = _month_range(_month_year(month, m.group(3), now), month)
            label = f"{start:%B %Y}"
        if word in {"before", "until", "till"}:
            _set_dates(pq, None, start if word == "before" else end, f"{word} {label}")
        elif word == "after":
            _set_dates(pq, end, None, f"after {label}")
        else:
            _set_dates(pq, start, None, f"since {label}")
        return _cut(q, m)

    for m in re.finditer(rf"\b(?:(in|from|during|of|on|around|for)\s+)?({MONTH_RE})(?:\s+({YEAR_RE}))?\b", q):
        if m.group(2) in AMBIGUOUS_MONTHS and not (m.group(1) or m.group(3)):
            continue                                  # "may" as in "I may have saved"
        month = MONTHS[m.group(2)]
        start, end = _month_range(_month_year(month, m.group(3), now), month)
        _set_dates(pq, start, end, f"in {start:%B %Y}")
        return _cut(q, m)

    m = re.search(r"\btoday\b", q)
    if m:
        _set_dates(pq, today, None, "today")
        return _cut(q, m)
    m = re.search(r"\byesterday\b", q)
    if m:
        _set_dates(pq, today - timedelta(days=1), today, "yesterday")
        return _cut(q, m)

    m = re.search(r"\b(?:in\s+the\s+)?(?:last|past|previous)\s+(\d+|a|one|two|three|few)\s+(days?|weeks?|months?)\b", q)
    if m:
        n = {"a": 1, "one": 1, "two": 2, "three": 3, "few": 3}.get(m.group(1)) or int(m.group(1))
        unit = m.group(2).rstrip("s")
        days = n * {"day": 1, "week": 7, "month": 30}[unit]
        _set_dates(pq, today - timedelta(days=days - 1) if unit == "day" else now - timedelta(days=days),
                   None, f"in the last {n} {unit}{'s' * (n > 1)}")
        return _cut(q, m)

    m = re.search(r"\b(\d+|a|one|two|three)\s+(days?|weeks?|months?)\s+ago\b", q)
    if m:
        n = {"a": 1, "one": 1, "two": 2, "three": 3}.get(m.group(1)) or int(m.group(1))
        unit = m.group(2).rstrip("s")
        if unit == "day":
            day = today - timedelta(days=n)
            _set_dates(pq, day, day + timedelta(days=1), f"{n} day{'s' * (n > 1)} ago")
        elif unit == "week":
            monday = today - timedelta(days=today.weekday()) - timedelta(weeks=n)
            _set_dates(pq, monday, monday + timedelta(days=7), f"the week of {monday:%d %b}")
        else:
            y, mo = now.year, now.month - n
            while mo < 1:
                y, mo = y - 1, mo + 12
            start, end = _month_range(y, mo)
            _set_dates(pq, start, end, f"in {start:%B %Y}")
        return _cut(q, m)

    m = re.search(r"\b(this|last|past|previous)\s+(week|month|year)\b", q)
    if m:
        which, unit = m.group(1), m.group(2)
        if unit == "week":
            monday = today - timedelta(days=today.weekday())
            start, end = (monday, None) if which == "this" else (monday - timedelta(days=7), monday)
        elif unit == "month":
            first = today.replace(day=1)
            if which == "this":
                start, end = first, None
            else:
                start = (first - timedelta(days=1)).replace(day=1)
                end = first
        else:
            jan1 = today.replace(month=1, day=1)
            start, end = (jan1, None) if which == "this" else (jan1.replace(year=jan1.year - 1), jan1)
        _set_dates(pq, start, end, f"{'this' if which == 'this' else 'last'} {unit}")
        return _cut(q, m)

    m = re.search(rf"\b(?:in|from|during|of)\s+({YEAR_RE})\b", q)
    if m:
        y = int(m.group(1))
        _set_dates(pq, datetime(y, 1, 1), datetime(y + 1, 1, 1), f"in {y}")
        return _cut(q, m)
    return q


KNOWN_RE = r"(desktop|desk\s+top|downloads?|documents|docs|pictures|photos|music|videos|onedrive)"
ARRIVAL_RE = r"\b(added|add|put|moved|move|copied|pasted|dropped|downloaded|download|received|got|placed|new)\b"


def _parse_places(q: str, pq: ParsedQuery) -> str:
    """'on my desktop', 'in downloads', 'in my DBMS lab folder', 'added', 'downloaded'."""
    if re.search(ARRIVAL_RE, q):
        pq.time_field = "arrived"
        if re.search(r"\bnew\b", q) and pq.sort == "relevance":
            pq.sort = "newest"
    m = re.search(rf"\b(?:in|inside|on|from|to|into|onto|under|within|at)\s+(?:my\s+|the\s+)?{KNOWN_RE}(?:\s+folder)?\b", q)
    if m:
        from .places import canonical

        word = canonical(re.sub(r"\s+", " ", m.group(1)))
        pq.known_folder = "desktop" if word == "desk top" else word
        if pq.known_folder == "download":
            pq.known_folder = "downloads"
        return _cut(q, m)
    m = re.search(r"\b(?:in|inside|from|under|within|into|to|of)\s+(?:my\s+|the\s+|our\s+)?"
                  r"((?:[\w&+#.\-]+\s+){0,3}?[\w&+#.\-]+)\s+(?:folder|directory|dir)\b", q)
    if m:
        pq.folder_phrase = m.group(1).strip()
        return _cut(q, m)
    m = re.search(r"\b(?:in|from|on)\s+(?:my\s+)?([a-z]):\s*(?:drive)?\b|\b([a-z])\s+drive\b", q)
    if m:
        pq.folder_phrase = f"{(m.group(1) or m.group(2)).upper()}:"
        return _cut(q, m)
    return q


# Ordinary words that also name a file type: "photos on desktop" is a type,
# "docker notes on building images" is a topic.
GENERIC_TYPES = {"image", "video", "audio", "archive", "installer"}


def _used_as_topic(q: str, m: re.Match) -> bool:
    if m.group(0).lstrip().startswith("."):               # ".jpg" is always a type
        return False
    before = re.findall(r"[a-z0-9+#]+", q[: m.start()])
    return bool(before) and before[-1] not in FILLER and before[-1] not in {
        "my", "the", "all", "some", "any", "those", "these", "find", "show", "list", "get", "open", "new"}


def _parse_types(q: str, pq: ParsedQuery) -> str:
    labels = []
    for pattern, label in TYPE_PATTERNS:
        m = re.search(pattern, q)
        if m:
            if label in GENERIC_TYPES and _used_as_topic(q, m):
                continue
            labels.append(label)
            q = re.sub(pattern, " ", q)
    if labels:
        pq.exts = set().union(*(config.TYPE_GROUPS[l] for l in labels))
        pq.type_label = "/".join(labels)
    return q


def _topic(q: str) -> str:
    q = re.sub(r"'s\b", "", q)
    toks = re.findall(r"[a-z0-9+#]+", q)
    return " ".join(t for t in toks if t not in FILLER)


def _target(q: str) -> tuple[int | None, str]:
    """Which listed result a command points at: 'open 2', 'similar to #3', 'the second one'."""
    m = re.search(r"(?:#\s*|\bno\.?\s*|\bnumber\s+|\bresult\s+|\bto\s+)(\d{1,2})(?:st|nd|rd|th)?\b", q)
    if m:
        return int(m.group(1)), _cut(q, m)
    m = re.search(r"\b(\d{1,2})(?:st|nd|rd|th)?\b", q)
    if m and not _topic(_cut(q, m)):          # the number is all there is: "open 2"
        return int(m.group(1)), _cut(q, m)
    m = re.search(rf"\b({'|'.join(ORDINALS)})\b(?:\s+one)?", q)
    if m:
        return ORDINALS[m.group(1)], _cut(q, m)
    return None, q


# --- main entry -------------------------------------------------------------
def parse_query(query: str, now: datetime | None = None) -> ParsedQuery:
    now = now or datetime.now()
    pq = ParsedQuery(raw=query)
    q = " ".join(query.lower().replace("\u2019", "'").split())
    q = re.sub(r"[?!,;:\"]", " ", q)
    q = re.sub(r"\.(?=\s|$)", " ", q).strip()

    if re.fullmatch(r"q|quit|exit|bye", q):
        pq.action = "quit"
        return pq
    if re.fullmatch(r"h|help|\?|commands", q):
        pq.action = "help"
        return pq
    if re.fullmatch(r"stats|status|index status", q):
        pq.action = "stats"
        return pq
    if re.fullmatch(r"(show\s+)?more( results)?|next( page)?", q):
        pq.action = "more"
        return pq

    if (re.match(r"^(show|open|reveal)\b.*\b(folder|explorer|location)\b", q)
            or re.match(r"^where\s+(is|was|are)\b", q) or re.match(r"^reveal\b", q)):
        pq.action = "reveal"
        q = re.sub(r"\b(show|open|reveal|where|is|was|are|containing|folder|explorer|location)\b", " ", q)
        pq.target, q = _target(q)

    elif re.match(r"^(open|launch|start)\b", q):
        pq.action = "open"
        q = re.sub(r"^(open|launch|start)\b", " ", q)
        pq.target, q = _target(q)

    elif re.search(r"\b(similar|copies|duplicates?|duplicated|versions?|resembl\w*|related)\b|\blike\s+(it|this|that)\b|\bother\s+cop(y|ies)\b", q):
        pq.action = "similar"
        q = re.sub(r"\b(similar|copies|duplicates?|duplicated|versions?|resembl\w*|related|like|other)\b", " ", q)
        pq.target, q = _target(q)

    # What remains describes a file: dates, types, order, topic.
    m = re.search(r"\b(?:top|first)\s+(\d{1,2})\b", q)
    if m:
        pq.limit = max(1, int(m.group(1)))
        q = _cut(q, m)
    elif re.search(r"\ball\b|\bevery\b", q):
        pq.limit = 50

    q = _parse_dates(q, pq, now)
    q = _parse_places(q, pq)
    q = _parse_types(q, pq)

    if re.search(r"\b(last|latest|newest|most\s+recent|recent|recently)\b", q):
        pq.sort = "newest"
    elif re.search(r"\b(oldest|earliest|first)\b", q):
        pq.sort = "oldest"

    pq.topic = _topic(q)
    if pq.exts and not set(pq.type_label.split("/")) & GENERIC_TYPES:   # "python notebook": restates the type
        pq.topic = " ".join(t for t in pq.topic.split() if t not in TYPE_HINT_WORDS)
    if pq.action == "find" and not pq.topic and re.match(r"^(only|just|filter|now|and|but)\b", q.strip()):
        pq.action = "refine"
    return pq


# --- optional LLM understanding ----------------------------------------------
LLM_SCHEMA = {
    "type": "object",
    "properties": {
        "topic": {"type": "string"},
        "date_from": {"type": ["string", "null"]},
        "date_to": {"type": ["string", "null"]},
        "sort": {"type": "string", "enum": ["relevance", "newest", "oldest"]},
        "file_type": {"type": "string", "enum": ["any"] + sorted(config.TYPE_GROUPS)},
    },
    "required": ["topic", "date_from", "date_to", "sort", "file_type"],
}


def llm_parse(query: str, now: datetime | None = None, model: str = config.LLM_MODEL,
              url: str = config.OLLAMA_URL, timeout: float = 20.0) -> ParsedQuery | None:
    """Ask a local Ollama model to fill the same fields. Returns None if unavailable."""
    now = now or datetime.now()
    system = (
        f"Today is {now:%A %d %B %Y}. The user is searching files on their own computer. "
        "Convert the request to JSON. topic: a few keywords describing what the file is "
        "about (no dates, no filler like 'find', 'file', 'saved'). date_from/date_to: "
        "YYYY-MM-DD bounds for when the file was saved, date_to exclusive, null if not "
        "mentioned; a month without a year means the most recent such month. sort: "
        "'newest' if they want the last/latest one, 'oldest' for the first/earliest, "
        "else 'relevance'. file_type: one of the enum values, 'any' if not mentioned."
    )
    body = json.dumps({
        "model": model, "stream": False, "format": LLM_SCHEMA,
        "options": {"temperature": 0},
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": query}],
    }).encode()
    try:
        req = urllib.request.Request(url.rstrip("/") + "/api/chat", data=body,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(json.loads(resp.read())["message"]["content"])
    except Exception:
        return None

    pq = ParsedQuery(raw=query, source=f"llm:{model}")
    pq.topic = _topic(str(data.get("topic", "")).lower())
    pq.sort = data.get("sort") if data.get("sort") in {"relevance", "newest", "oldest"} else "relevance"
    ftype = data.get("file_type")
    if ftype in config.TYPE_GROUPS:
        pq.exts, pq.type_label = set(config.TYPE_GROUPS[ftype]), ftype

    def as_date(value):
        try:
            return datetime.strptime(str(value)[:10], "%Y-%m-%d") if value else None
        except ValueError:
            return None

    start, end = as_date(data.get("date_from")), as_date(data.get("date_to"))
    if start and end and start >= end:
        start, end = end, start
    if start or end:
        label = " to ".join(f"{d:%d %b %Y}" for d in (start, end) if d)
        _set_dates(pq, start, end, label)
    return pq


def understand(query: str, now: datetime | None = None, use_llm: bool = False) -> ParsedQuery:
    """Rules always run (they own commands like 'open 2'); the LLM refines file descriptions."""
    pq = parse_query(query, now)
    if not use_llm or pq.action not in {"find", "similar", "open", "reveal"}:
        return pq
    if pq.action != "find" and not pq.topic:
        return pq                                     # "similar copies of it": nothing to describe
    smart = llm_parse(query, now)
    if smart is None:
        pq.notes.append("LLM unavailable; used rules")
        return pq
    smart.action, smart.target, smart.limit = pq.action, pq.target, pq.limit
    # Places and "added vs saved" come from the rules (folder names are not the LLM's job).
    smart.known_folder, smart.folder_phrase, smart.time_field = pq.known_folder, pq.folder_phrase, pq.time_field
    if not smart.topic:
        smart.topic = pq.topic
    elif pq.known_folder or pq.folder_phrase:
        place = {pq.known_folder, *pq.folder_phrase.split()} - {""}
        smart.topic = " ".join(w for w in smart.topic.split() if w.lower() not in place) or pq.topic
    return smart
