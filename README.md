# deskfind: ask your computer for files in plain English

`deskfind` is a local, private search engine for the files on your laptop. You type what you remember about a file:

```
deskfind> find the last lab manual work I saved in nov
```

and it understands that you mean *topic = "lab manual", saved in November, newest first*. It returns that file, and then:

```
deskfind> find similar copies of it
```

lists every copy and version of it: the identical copy in Downloads, the PDF you exported, the edited "final" version on your Desktop and a classmate's version.

Everything runs offline on your machine. No file content leaves your computer.

## Demo

```text
deskfind> find the last lab manual work i saved in nov
Understood: topic='lab manual', saved in November 2026, newest first  [rules]

 1. DBMS_Lab_Manual_Exp6-10.pdf  <- best answer
    saved 21 Nov 2026 17:55   10.5 KB   ...\demo_corpus\Sem3\DBMS Lab
    +1 exact copy (Downloads)
    match 0.63  (meaning 0.38, name 1.00, keyword 0.85)

 2. DBMS_Lab_Manual_Exp6-10.docx
    saved 21 Nov 2026 17:40   37.6 KB   ...\demo_corpus\Sem3\DBMS Lab

 3. OS_Lab_Manual.pdf
    saved 05 Nov 2026 14:00   5.7 KB    ...\demo_corpus\Sem3\OS Lab

deskfind> find similar copies of it
Similar to: DBMS_Lab_Manual_Exp6-10.pdf  (saved 21 Nov 2026 17:55)

Exact copies (1)
   1. DBMS_Lab_Manual_Exp6-10 (1).pdf    100%   saved 21 Nov 2026 17:55   Downloads
Same content (other format or name) (1)
   2. DBMS_Lab_Manual_Exp6-10.docx        98%   saved 21 Nov 2026 17:40   Sem3\DBMS Lab
Edited versions (2)
   3. lab manual final.docx               78%   saved 02 Dec 2026 21:15   Desktop
   4. Classmate_DBMS_Exp6-10.docx         77%   saved 03 Dec 2026 09:30   Shared
Related (same topic) (1)
   5. DBMS_Lab_Manual_Exp1-5.docx         73%   saved 10 Oct 2026 16:00   Sem3\DBMS Lab

deskfind> open 3
Opened: ...\Desktop\lab manual final.docx
```

The newest file saved in November in that folder is actually an ML assignment (28 Nov). A plain "sort by date" search would return it. deskfind first keeps only files that match *lab manual* and then sorts by date.

## Quick start (Windows, PowerShell)

```powershell
git clone https://github.com/pantulwarnavadeep/desktop-search-engine.git
cd desktop-search-engine
python -m venv .venv
.\.venv\Scripts\Activate.ps1          # if blocked: Set-ExecutionPolicy -Scope Process Bypass
pip install -r requirements.txt

python -m deskfind demo demo_corpus   # optional: a sample student folder
python -m deskfind index demo_corpus  # first run downloads the 90 MB MiniLM model
python -m deskfind chat
```

Index your own folders. Re-running `index` only re-reads files that changed:

```powershell
python -m deskfind index "$HOME\Documents" "$HOME\Desktop" "$HOME\Downloads"
python -m deskfind index                  # rescan everything indexed so far
python -m deskfind ask "ml assignment between oct and nov"
python -m deskfind similar "C:\path\to\file.docx"
python -m deskfind stats
```

The index is stored in `%LOCALAPPDATA%\deskfind\index.db`, outside the repo. Set `DESKFIND_DB` to put it somewhere else.

**GPU (optional):** embedding is the slow part of indexing, at about 70 text pieces per second on a laptop CPU. With an NVIDIA GPU, install the CUDA build of PyTorch for a large speed-up:
`pip install torch==2.7.1 --index-url https://download.pytorch.org/whl/cu128`

## What you can say

| You type | It does |
|---|---|
| `find the last lab manual I saved in nov` | topic + date window + newest first |
| `find similar copies of it` | copies and versions of the file just found |
| `similar to 3` | the same, for result #3 |
| `files similar to my dbms lab manual` | finds that file first, then its copies |
| `open it`, `open 2`, `open the second one` | opens it in its default app |
| `show it in folder`, `where is my os lab manual` | selects it in Explorer |
| `only pdfs`, `only last week` | narrows the previous search |
| `more` | next page of results |
| `latest python notebook`, `slides I made yesterday` | file-type filters |
| `ml assignment between oct and nov`, `before nov 2025`, `3 days ago`, `last month` | date phrases |

Optional: with [Ollama](https://ollama.com) running a small model (`ollama pull qwen2.5:3b`), add `--llm` to handle phrasing the rules don't cover. The model returns the same fields as JSON. If Ollama isn't running, deskfind falls back to the rules.

## How it works

```
                 index (once, then incremental)
 folders ─► scan ─► extract text ─► fingerprints ─► embeddings ─► SQLite
            skip venv/.git/AppData   sha256 of bytes   MiniLM: file "card"   files, chunks,
            ArduinoData, VMs         sha256 of words   + 160-word chunks     FTS5 keyword index
            OneDrive placeholders    MinHash (5-word groups)

                 ask
 "last lab manual in nov" ─► parser ─► {topic, date range, sort, type, action}
                                           │
            filter by date/type (SQL) ◄────┘
            score = 0.55 meaning + 0.25 filename + 0.20 keywords (BM25)
            keep files close to the best score, then sort by date
            fold exact duplicates into one result
            remember the results  ─►  "it", "#3", "only pdfs", "more"
```

**Understanding the request** (`query_parser.py`). Regex rules extract the date window: month names (a month without a year means the most recent one), `last week`, `3 days ago`, `between oct and nov`, `before/after/since`. They also pick up the sort order (`last`, `latest` or `oldest`), file types, result numbers and commands. Whatever remains, minus filler words, is the topic. "May" and "March" count as months only when they look like dates ("in may", "march 2025"), so "I may have saved it" isn't a date.

**Ranking** (`search.py`). Three signals are combined:

- **Meaning:** cosine similarity between the topic and the file's *card* (name, folder and first 15 words) or its best-matching 160-word chunk. Adding more opening text drowns out what the file is: with 120 words, "lab manual" scored 0.15 against a lab manual, and with 15 words it scores about 0.4.
- **Filename:** fuzzy token match against the name and folder, so `DBMS_Lab_Manual_Exp6-10` matches "dbms lab manual".
- **Keywords:** SQLite FTS5 BM25 with stemming.

For "last"/"oldest" queries, files below 75% of the best score are dropped before sorting by date. This step is what makes "last lab manual" return a lab manual.

**Similar copies.** Different kinds of "copy" get different tests:

| Group | Test | Catches |
|---|---|---|
| Exact copies | same SHA-256 of the bytes | `file (1).pdf` in Downloads |
| Same content | same hash of the normalized words, or MinHash Jaccard ≥ 0.90 | `.docx` and its exported `.pdf` |
| Edited versions | MinHash Jaccard ≥ 0.45 on 5-word groups | "final" versions, a friend's copy |
| Same file name | name without `(1)`, `- Copy`, `_final`, `_v2` | cloud-only copies with no readable text |
| Related | cosine of mean chunk embeddings ≥ 0.70 | other experiments of the same lab |

**Windows details.** `modified` time is "saved". Copies keep it, but get a new *created* time, which is used to tell the original from its copies. OneDrive "online-only" files are indexed by name and date only, because reading them would trigger a download. Files under a drive that isn't connected keep their entries. Word lock files (`~$...`) are skipped.

## Project layout

```
deskfind/
  cli.py           commands and terminal output
  session.py       conversation memory ("it", "#2", "only pdfs", "more")
  query_parser.py  plain English -> ParsedQuery (rules + optional Ollama)
  search.py        ranking and similar-copy groups
  indexer.py       incremental scan, extraction, fingerprints, batched embeddings
  extract.py       pdf, docx, pptx, xlsx, ipynb, html, code and text
  features.py      hashes, MinHash, file cards, chunks, copy-name normalisation
  embedder.py      MiniLM (sentence-transformers) or an offline hashing embedder
  db.py            SQLite schema (files, chunks, FTS5)
  demo.py          builds the sample student folder used in the demo and tests
tests/             36 tests; offline, about 5 s
```

## Tests

```powershell
pip install pytest
python -m pytest -q
```

The tests build the demo folder in a temp directory and index it with the offline hashing embedder, so they need no model download. They cover date parsing, follow-up commands, "last lab manual in Nov", all copy groups, incremental re-indexing, unplugged drives and OneDrive placeholders.

## Measured performance (CPU-only laptop, 325 files)

| Step | Time |
|---|---|
| First index | 73 s (about 25 s of that is loading PyTorch and the model) |
| Re-index, nothing changed | under 1 s |
| Search | 5–90 ms |
| Similar copies | about 1 ms |

## Limitations and next steps

- Scanned PDFs and images have no text yet. Next: OCR with Tesseract.
- Dates are file-system dates. Files from WhatsApp or Google Drive get the download time as their "saved" date.
- Thresholds were tuned on the demo folder. Build a set of about 20 real queries with known answers and tune against it.
- All vectors are held in memory, which is fine up to tens of thousands of files. Beyond that: `MinHashLSH` and sqlite-vec or FAISS.
- Planned: Watchdog for live re-indexing, a PySide6 window with a global hotkey, and question answering over the found files with a local LLM.

## License

Copyright (C) 2026 Navadeep Pantulwar

deskfind is free software, licensed under the [GNU Affero General Public License v3.0 or later](LICENSE).
You may use, study, change and share it. If you distribute it, or let others use a modified version
over a network, you must publish the complete source code of your version under the same license.
