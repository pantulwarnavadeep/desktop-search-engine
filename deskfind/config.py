# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Navadeep Pantulwar
"""Central settings: paths, file types, folders to skip and ranking thresholds."""
from __future__ import annotations

import os
from pathlib import Path


def default_db_path() -> Path:
    """Index lives outside the repo so personal data never ends up in git."""
    env = os.environ.get("DESKFIND_DB")
    if env:
        return Path(env)
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".local" / "share")
    return Path(base) / "deskfind" / "index.db"


EMBED_MODEL = os.environ.get("DESKFIND_MODEL", "sentence-transformers/all-MiniLM-L6-v2")
LLM_MODEL = os.environ.get("DESKFIND_LLM_MODEL", "qwen2.5:3b")
OLLAMA_URL = os.environ.get("DESKFIND_OLLAMA_URL", "http://localhost:11434")

# --- File types -------------------------------------------------------------
CODE_EXTS = {
    ".py", ".java", ".c", ".h", ".cpp", ".hpp", ".cs", ".js", ".ts", ".jsx", ".tsx",
    ".go", ".rs", ".kt", ".r", ".m", ".sql", ".sh", ".ps1", ".bat",
}
PLAIN_EXTS = {
    ".txt", ".md", ".rst", ".log", ".tex", ".json", ".xml", ".yaml", ".yml",
    ".csv", ".html", ".htm", ".css",
}
DOC_EXTS = {".pdf", ".docx", ".pptx", ".xlsx", ".ipynb"}
SUPPORTED = CODE_EXTS | PLAIN_EXTS | DOC_EXTS

# Words a user might say -> extensions they mean.
TYPE_GROUPS: dict[str, set[str]] = {
    "pdf": {".pdf"},
    "word": {".docx"},
    "slides": {".pptx"},
    "spreadsheet": {".xlsx", ".csv"},
    "notebook": {".ipynb"},
    "text": {".txt", ".md"},
    "python": {".py", ".ipynb"},
    "code": CODE_EXTS,
}

# Folder names never worth indexing (compared lowercase).
SKIP_DIRS = {
    ".git", ".svn", ".hg", ".venv", "venv", "env", "__pycache__", "node_modules",
    "site-packages", "dist", "build", ".idea", ".vscode", ".pytest_cache",
    ".mypy_cache", ".tox", ".gradle", "target", "bin", "obj",
    "appdata", "windows", "program files", "program files (x86)", "programdata",
    "$recycle.bin", "system volume information", "recovery",
    "arduinodata",          # Arduino IDE package cache (thousands of library headers)
    "virtual machines",     # VMware's default VM folder (disk images and vmware.log)
}

# Windows attributes for cloud-only placeholders (OneDrive "Files On-Demand").
# Reading such a file forces a download, so we index its name and dates only.
FILE_ATTRIBUTE_OFFLINE = 0x1000
FILE_ATTRIBUTE_RECALL_ON_OPEN = 0x40000
FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS = 0x400000
CLOUD_ATTRS = FILE_ATTRIBUTE_OFFLINE | FILE_ATTRIBUTE_RECALL_ON_OPEN | FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS

# --- Indexing limits --------------------------------------------------------
MAX_FILE_BYTES = 50 * 1024 * 1024      # bigger files: metadata only
MAX_TEXT_CHARS = 400_000               # text kept per file
MAX_PDF_PAGES = 300
CARD_HEAD_WORDS = 15                   # title-sized opening; more text drowns the identity
CHUNK_WORDS = 160                      # MiniLM reads ~256 tokens; 160 words fits
MAX_CHUNKS = 16                        # chunks embedded per file
MIN_WORDS_FOR_FINGERPRINT = 30         # below this, MinHash is too noisy
SHINGLE_SIZE = 5
NUM_PERM = 128
BATCH_FILES = 32                       # files embedded per batch

# --- Ranking ----------------------------------------------------------------
W_MEANING, W_NAME, W_KEYWORD = 0.55, 0.25, 0.20
MIN_SCORE = 0.35          # below this a match is reported as weak
RELATIVE_GATE = 0.75      # for "last/newest": keep files scoring >= 75% of the best

# --- Similar-copy thresholds (MinHash Jaccard / cosine) ----------------------
SAME_CONTENT_JACCARD = 0.90
EDITED_JACCARD = 0.45
RELATED_COSINE = 0.70
MAX_RELATED = 10
