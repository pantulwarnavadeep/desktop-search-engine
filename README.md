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

It covers the **whole PC**. Every file on every local drive is catalogued in its place in the folder tree, and documents are also read. When you drop a file on the Desktop, move a folder or rename a photo, `deskfind watch` notices within seconds. The next question then takes it into account:

```
deskfind> what did I add to my desktop today
deskfind> lab manual in my dbms folder
deskfind> history of it              (where it was before it was moved)
```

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

## Install (Windows 10/11)

Download `deskfind-setup-<version>.exe` from the [Releases](https://github.com/pantulwarnavadeep/desktop-search-engine/releases) page and run it. It installs for your user only: no administrator rights, no Python, nothing downloaded later (the search model is inside). On first start it asks what to search (Desktop/Documents/Downloads, the whole PC or chosen folders) and whether to start at sign-in, then reads your files in the background while you can already search with **Alt+Space**. Uninstall from Settings > Apps; it asks before deleting the index, and never touches your files.

The installer is not code-signed yet, so Windows SmartScreen may say "Windows protected your PC": click **More info > Run anyway**, or build it yourself (below).

## Quick start from source (Windows, PowerShell)

```powershell
git clone https://github.com/pantulwarnavadeep/desktop-search-engine.git
cd desktop-search-engine
python -m venv .venv
.\.venv\Scripts\Activate.ps1          # if blocked: Set-ExecutionPolicy -Scope Process Bypass
pip install -r requirements.txt

python -m deskfind demo demo_corpus   # optional: a sample student folder
python -m deskfind index demo_corpus  # first run fetches the search model once (about 90 MB)
python -m deskfind chat
```

Index the whole PC, or just some folders. Re-running `index` only re-reads files that changed:

```powershell
python -m deskfind index --pc             # every local drive; Windows, Program Files, AppData excluded
python -m deskfind index desktop downloads documents     # or known folders / any paths
python -m deskfind watch                  # keep it live: new, moved, renamed, deleted files
python -m deskfind chat --watch           # chat and watch in one window
python -m deskfind recent                 # what changed lately
python -m deskfind exclude "A:\datasets"  # never index a folder (exclude --remove to undo)
python -m deskfind ask "ml assignment between oct and nov"
python -m deskfind similar "C:\path\to\file.docx"
python -m deskfind stats
```

**Scanned PDFs** are read automatically:

- **Printed scans:** Windows' built-in OCR, with no download, at 0.1–0.3 s a page.
- **Handwritten notes:** Windows OCR can't read handwriting; it returns noise. deskfind notices: if under 60% of the output is real words, the noise is not indexed and the file is queued. Then:

```powershell
lms server start; lms load google/gemma-4-e4b --gpu max   # any local model that reads images (LM Studio)
python -m deskfind ocr --list                            # what is waiting
python -m deskfind ocr                                   # transcribe them (about 20 s a page on a laptop GPU)
```

Ollama works too: `deskfind ocr --url http://localhost:11434/v1`. Transcripts are stored by the file's content hash, so a moved, renamed or copied scan is never transcribed twice. Every page is saved as soon as it is read, so a run that stops (Ctrl+C, low memory) resumes at the next page, and files with the fewest pages go first.

**Or let the watcher do it while you are away.** The vision model needs about 5 GB of RAM, too much to hold while you work, so, like the Windows Search indexer, this backs off while you use the PC:

```powershell
python -m deskfind ocr auto on desktop A:     # folders to cover (default: Desktop)
python -m deskfind ocr auto status            # what is waiting, and why it is or isn't running
python -m deskfind ocr auto off
```

It starts only after 10 minutes with no keyboard or mouse input, on mains power, with no full-screen app, game or presentation, and with 5 GB of RAM free (1.5 GB if the model is already loaded). It then loads the model in LM Studio (`lms load`), reads one page at a time, and stops before the next page the moment you touch the PC, RAM drops below 1 GB or you unplug. It unloads whatever it loaded, even after a crash (recorded in the index and cleaned up at the next start), and the watcher indexes the finished files. Measured here: loading the model took free RAM from 3.5 GB to 0.8 GB, which is why the start threshold is 5 GB. With a browser and the usual apps open on a 16 GB laptop it may simply not start; `ocr auto status` says so.

| Engine on the author's scans | Printed textbook page | Handwritten notes (3 pages) |
|---|---|---|
| Windows OCR | 10/10 key words, 0.1 s | 0/10 |
| RapidOCR (PaddleOCR, ONNX) | 10/10, 5 s | 0–1/10 |
| Gemma 4 E4B via LM Studio, RTX 4060 | — | 4–10/10, 17–24 s |

**The desktop app** puts deskfind in the system tray. Press **Alt+Space** anywhere to open a search box, type a question and press Enter. Press Enter again to open the top result. It understands the same follow-ups as `chat` ("only pdfs", "more", "similar to 2", "recent changes"). The same process keeps the index live and runs the idle-time handwriting OCR, so it replaces the separate watcher.

```powershell
pip install PySide6-Essentials==6.9.1    # Qt for Python (72 MB download)
python -m deskfind tray                  # or: tray --hotkey ctrl+shift+f (remembered)
```

| In the search box | |
|---|---|
| Enter | search; Enter again opens the highlighted file |
| Up / Down | move through results |
| Ctrl+Enter | show the file in File Explorer |
| Ctrl+S | find copies and versions of it (grouped) |
| Right-click | open, show in folder, find similar, copy path |
| Esc, or click elsewhere | hide |
| Drag the edge or the text lines | move the box; it opens there next time, also after a restart |
| Double-click the edge | put it back in the middle |
| Ctrl+M, or the microphone in the box | speak instead of typing (see below) |
| **+**, or Ctrl+O | search one folder only (a new folder is read first, then kept); also "Look inside files..." and your last 5 folders |
| Drop a folder / files on the box | search that folder / look inside those files |
| Ctrl+F, or *Look inside these files* | find words inside the files you just found (see below) |
| Esc, Backspace in an empty box, or ✕ on a tag | go back one step (Esc also stops a running look-inside) |

If Alt+Space is taken by another app, it uses Ctrl+Shift+Space and says so. Starting it a second time just opens the first one's box. Measured with a 62,539-file index: ready 3 s after start, 304 MB; the first search takes 0.38 s (it loads the model), later ones about 150 ms. The model is unloaded after 10 idle minutes (460 MB back to 315 MB) and reloads in 0.3 s. The window follows Windows' light or dark mode.

**Look inside the files you found.** Ask for *"lab manuals this month"*, get 10, then press Ctrl+F (or click *Look inside these files*) and type the words you remember, e.g. `ER diagram`. Or just say it: *"the one that mentions ER diagram"*, *"which one has stored procedures"*. deskfind reads every page of those files (pdf pages, slides, sheets, parts of Word files; scans and photos through Windows OCR) and lists the files that have the words, with the page and the passage in bold:

```
DBMS_Lab_Manual.pdf   p. 3 · exact words
Experiment 3: draw the **ER diagram** of the library and apply 3NF normalization.
```

It prefers the exact words, then all the words on one page, then a close spelling (*normalisation* finds *normalization*), and only if none of those, the passage closest in meaning (labelled so). Ask again to narrow further; Esc or `back` goes back to the full list. Each page is read once: asking again is instant, and a changed file is read afresh (the text is kept in the index for 120 days). Online-only OneDrive files are skipped, never downloaded. Pages that look handwritten aren't guessed at: a button *Also read handwriting in N files (slow)* reads them with the local vision model (see OCR), only when you click it. In the terminal: `python -m deskfind inside "ER diagram" <files or folders>`, and `python -m deskfind ask --in <folder> "lab manual"` searches one folder (reading it first if it's new).

**Speak instead of typing.** Click the microphone at the right of the box (or press Ctrl+M) and say what you want, e.g. *"find the last lab manual I saved in November"*. It stops listening when you pause (or click the mic again), writes down what you said and searches. Follow-ups work by voice too: *"similar to two"* becomes `similar to 2`, *"open the second one"* becomes `open 2`. The words are worked out on this PC by [Whisper](https://github.com/openai/whisper) base on ONNX Runtime (8-bit, about 100 MB, 0.3 s per question here); no sound leaves the PC. The installed app includes the model; from source, run `python -m deskfind voice convert` once (it converts the copy in your Hugging Face cache, or use `voice download`).

```powershell
python -m deskfind voice status          # model, language, which microphone
python -m deskfind voice listen          # try the microphone: prints what it heard
python -m deskfind voice language hi     # en (default), hi, te, ta, ... or auto
```

If it only ever hears silence, Windows is blocking the microphone: Settings > Privacy & security > Microphone > *Let desktop apps access your microphone*.

**Start at login** (per user, no admin):

```powershell
python -m deskfind autostart on       # Startup apps entry: the tray app (or just the watcher without PySide6)
python -m deskfind autostart status   # is it set up, and is a watcher running now?
python -m deskfind stop               # stop the running watcher
python -m deskfind autostart off      # or turn it off in Settings > Apps > Startup
```

The background watcher is built to be cheap to keep running:

- **It starts 2 minutes after login**, so it doesn't compete with your other startup apps.
- **It runs at below-normal priority** with no window, and logs to `%LOCALAPPDATA%\deskfind\watch.log`.
- **It's split into two processes.** The watcher (about 80 MB) only notices which folders changed. A separate worker process does the reading and embedding: about 0.7–2 GB, at most 4 CPU threads. The worker exits after 5 idle minutes. Unloading the model inside a running process gives back almost nothing (measured: 46 of 700 MB), so a separate process is the only way to really return the memory.
- **Only one watcher runs per index** (lock file). `chat --watch` uses the background one if it's running.

Known folders such as `desktop` are asked from Windows rather than guessed, because they are often redirected (for example to `OneDrive\Pictures\Desktop`).

The index is stored in `%LOCALAPPDATA%\deskfind\index.db`, outside the repo. Set `DESKFIND_DB` to put it somewhere else.

**The search model** (all-MiniLM-L6-v2) runs on ONNX Runtime, not PyTorch. It is the same model with the same weights, so the vectors are identical, but much lighter. Measured on the author's laptop (CPU, 600 real text chunks), each in its own process:

| | ONNX Runtime | PyTorch (sentence-transformers) |
|---|---|---|
| Load | 0.3 s | 9.6 s |
| RAM | 288 MB | 983 MB |
| Speed | 90 chunks/s | 82 chunks/s |
| Installed packages | about 96 MB (onnxruntime 41, onnx 43, tokenizers 7, huggingface-hub 5) | about 1.3 GB (torch 1,194, transformers 95, sentence-transformers 3) |
| Vectors vs. each other | cosine 1.000000 on 2,000 chunks; same top-5 on 10 real queries | |

The model files (`model.onnx`, `tokenizer.json`, 92 MB) live in `%USERPROFILE%\.cache\deskfind\models` (`DESKFIND_MODEL_DIR` to move them). The first `deskfind index` makes them: it converts a PyTorch copy if one is already on the PC, and otherwise downloads the ONNX export published on the model's Hugging Face page. Attention, LayerNorm and GELU are then fused into single operations (about 25% faster, identical output). `deskfind model status | convert | download` does this by hand. Searching never downloads anything. `DESKFIND_EMBEDDER=torch` (with `pip install -r requirements-torch.txt`) uses the old PyTorch route.

## What you can say

| You type | It does |
|---|---|
| `find the last lab manual I saved in nov` | topic + date window + newest first |
| `find similar copies of it` | copies and versions of the file just found |
| `similar to 3` | the same, for result #3 |
| `files similar to my dbms lab manual` | finds that file first, then its copies |
| `open it`, `open 2`, `open the second one` | opens it in its default app |
| `show it in folder`, `where is my os lab manual` | selects it in Explorer |
| `only pdfs`, `only last week`, `only on desktop` | narrows the previous search |
| `what did I add to my desktop today`, `the pdf I downloaded yesterday` | *added* time, not saved time |
| `lab manual in my dbms folder`, `photos in downloads`, `videos on A drive` | searches one folder tree |
| `recent changes`, `history of it` | new / moved / renamed / deleted files |
| `more` | next page of results |
| `the one that mentions ER diagram`, `which one has triggers`, `inside: round robin` | reads every page of the files just found and lists those with the words, page and passage |
| `read handwriting`, `back` | also read handwritten pages (slow) / go back to the files from before |
| `latest python notebook`, `slides I made yesterday` | file-type filters |
| `ml assignment between oct and nov`, `before nov 2025`, `3 days ago`, `last month` | date phrases |

Optional: with [Ollama](https://ollama.com) running a small model (`ollama pull qwen2.5:3b`), add `--llm` to handle phrasing the rules don't cover. The model returns the same fields as JSON. If Ollama isn't running, deskfind falls back to the rules.

## How it works

### Whole-PC catalogue

Research notes (Windows Search internals, voidtools Everything, the NTFS USN journal) led to this design:

- **Two tiers, like Windows Search.** Every file gets a catalogue row: name, folder, size, dates, and a name embedding. Only documents deskfind can read get the *content* tier: text, keyword index, chunk embeddings and MinHash. On this laptop that's about 54,000 catalogued files, of which about 6,500 are read.
- **Folder tree.** A `folders` table with parent links. Paths display as `Desktop > Sem3 > DBMS`, and "in my dbms folder" means that folder's whole subtree. Folder names are matched fuzzily.
- **Moves and renames are recognised, not re-read.** Each file's NTFS file ID (`st_ino`) is stored. It survives a move or rename, so a file that vanished from one path and appeared at another is the same file. It keeps its vectors and gets a `moved` or `renamed` event. Without an ID (for example on FAT drives), deskfind falls back to matching name + size + date.
- **"Added" time.** The first scan of a drive records nothing, to avoid flooding the history. After that, each new file gets the time it arrived. Older files use Windows' creation time, which downloads and copies set.
- **Live updates without admin.** The NTFS change journal (what Everything uses) needs administrator rights. Instead, `watch` uses `ReadDirectoryChangesW` (through watchdog) only to learn *which folders* changed. After 2 quiet seconds it rescans just those folders, with the normal scanner. Those notifications can be lost under heavy load, so a full reconcile scan runs every 15 minutes. A full scan of 54,000 files takes about 1 second when nothing changed.
- **Not read:** installed programs (a folder with an uninstaller, or `.exe` + DLLs), folders with more than 200 files of one non-document type (datasets, frame dumps), files that look like secrets (`.pem`, `.kdbx`, names containing *password*, *token*, *credential*...), binary files with text extensions, and OneDrive online-only files. They stay findable by name.
- **Search scales by bounding the work.** Filters (date, type, folder subtree) run first. Then at most 1,500 candidates are fully scored: the best by meaning, plus every hit from the keyword index and a trigram index of file and folder names.

### Finding and ranking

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
  search.py        ranking, folder scoping and similar-copy groups
  indexer.py       whole-PC scan, folder tree, move/rename detection, tiers, embeddings
  watch.py         live updates: watcher + on-demand worker process, lock, start at login
  tray.py          the desktop app: tray icon, Alt+Space search box, watcher in the same process
  voice.py         speaking instead of typing: microphone, Whisper on ONNX Runtime, spoken follow-ups
  inside.py        looking inside files: every page read (OCR for pictures), exact/word/spelling/meaning matches, page cache
  ocr.py           scanned PDFs: Windows OCR (printed) and a local vision model (handwriting)
  handwriting.py   the handwriting queue: fewest pages first, every page saved, resumable
  autoocr.py       idle-time handwriting OCR in the watcher; loads/unloads the model in LM Studio
  places.py        real Desktop/Downloads/... locations, local drives, pretty paths
  extract.py       pdf, docx, pptx, xlsx, ipynb, html, code and text
  features.py      hashes, MinHash, file cards, chunks, copy-name normalisation
  embedder.py      MiniLM on ONNX Runtime (or PyTorch), model conversion/download, hashing embedder for tests
  db.py            SQLite schema (roots, folders, files, events, chunks, FTS5, trigram names)
  demo.py          builds the sample student folder used in the demo and tests
packaging/          build.py, PyInstaller recipe, Inno Setup script, app/CLI entry points
tests/             167 tests; offline, about 25 s
```

## Building the installer

```powershell
pip install -r packaging/requirements-build.txt     # PyInstaller; also install Inno Setup 6 (per-user is fine)
python packaging/build.py                           # -> dist/deskfind-setup-<version>.exe
python packaging/build.py --no-installer            # only the portable dist/deskfind folder
```

`build.py` paints the icon, bundles the tray app (`deskfind-app.exe`, no console) and the CLI (`deskfind.exe`) in one folder with the ONNX search and speech models, leaves out what the app never loads (PyTorch, the Hugging Face client, Jupyter, pymupdf's layout models, Qt's software OpenGL), then smoke-tests the built exe on the demo files: it must index them with the bundled model, find the November lab manual, read a scan through Windows OCR, understand the same question spoken by Windows' offline voice, and start the tray app (also on a PC where deskfind never ran). Only then does Inno Setup (`packaging/deskfind.iss`) make the installer.

## Tests

```powershell
pip install pytest
python -m pytest -q
```

The tests build the demo folder in a temp directory and index it with the offline hashing embedder, so they need no model download. They cover date parsing, follow-up commands, "last lab manual in Nov", all copy groups, incremental re-indexing, unplugged drives and OneDrive placeholders. They also cover the folder tree, moves and renames, "added" time, folder-scoped questions, secrets, bulk and program folders, exclusions, a live watcher picking up a new file, scanned-PDF OCR, and handwriting runs that resume page by page and pause when you come back. Voice tests feed recorded sound (never the real microphone): when listening stops, spoken follow-ups, Whisper's features against its own feature extractor, and real transcription of Windows' offline voice. Look-inside tests check the right file and page for exact words, all words on one page, close spellings and meaning, scans read by OCR, handwriting read only when asked, the page cache, skipped files, stopping, and the box's +, tags, Ctrl+F, Esc/Backspace and dropped files.

## Measured performance (CPU-only laptop)

Whole PC, two drives: 62,545 files in 2,834 folders, of which 6,537 documents were read.

| Step | Time |
|---|---|
| Walk both drives (names, sizes, dates) | about 3 s |
| First full index | about 20 min, mostly embedding text on the CPU (much faster with a CUDA GPU) |
| Re-index, nothing changed | a few seconds (loading the model takes 0.3 s with ONNX; it was about 10–25 s with PyTorch) |
| Live update after adding/moving/renaming a file | 2–8 s |
| Load the index for searching | about 7 s |
| Search | 1–105 ms |
| Similar copies | 12 ms (the first call after loading: about 0.5 s) |
| Memory while indexing | about 2.4 GB peak with PyTorch (first full index); a re-index on ONNX peaked at 395 MB (a first full index on ONNX is not re-measured yet) |

## Limitations and next steps

- Photos and screenshots (`.png`, `.jpg`) are not OCR'd when indexing, only scanned PDFs; looking inside them (Ctrl+F) does read them. Looking inside reads up to 30 files and 1,000 pages at a time. Handwriting needs a local vision model: run `deskfind ocr`, or turn on `deskfind ocr auto` and leave the PC idle with enough free RAM.
- Dates are file-system dates. Files from WhatsApp or Google Drive get the download time as their "saved" date.
- Thresholds were tuned on the demo folder. Build a set of about 20 real queries with known answers and tune against it.
- All vectors are held in memory (about 100 MB for 50,000 files). Beyond a few hundred thousand files: `MinHashLSH` and an HNSW index (FAISS or sqlite-vec).
- Changes made while the watcher isn't running are picked up by its catch-up scan at the next start. The first change after an idle period takes a few seconds longer, to start the worker and load the model.
- With admin rights, reading the USN change journal would also catch changes made while deskfind was off, even renames, with no rescan. Not done, so deskfind can run as a normal user.
- Planned: a code-signed installer and automatic updates, and question answering over the found files with a local LLM.

## License

Copyright (C) 2026 Navadeep Pantulwar

deskfind is free software, licensed under the [GNU Affero General Public License v3.0 or later](LICENSE).
You may use, study, change and share it. If you distribute it, or let others use a modified version
over a network, you must publish the complete source code of your version under the same license.
