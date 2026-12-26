# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Navadeep Pantulwar
"""Central settings: paths, file types, folders to skip and ranking thresholds."""
from __future__ import annotations

import os
import sys
from pathlib import Path

# Running from the installed app (PyInstaller) rather than from source.
FROZEN = bool(getattr(sys, "frozen", False))
APP_DIR = Path(sys.executable).resolve().parent if FROZEN else None
BUNDLE_DIR = Path(getattr(sys, "_MEIPASS", APP_DIR or ".")) if FROZEN else None


def cli_argv(*args: str) -> list[str]:
    """How to run a deskfind command in a separate console process (no window is shown).

    Installed: deskfind.exe next to the app. From source: console python -m deskfind
    (pythonw has no usable pipes).
    """
    if FROZEN:
        return [str(APP_DIR / "deskfind.exe"), *args]
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe" and exe.with_name("python.exe").exists():
        exe = exe.with_name("python.exe")
    return [str(exe), "-m", "deskfind", *args]


def default_db_path() -> Path:
    """Index lives outside the repo so personal data never ends up in git."""
    env = os.environ.get("DESKFIND_DB")
    if env:
        return Path(env)
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".local" / "share")
    return Path(base) / "deskfind" / "index.db"


EMBED_MODEL = os.environ.get("DESKFIND_MODEL", "sentence-transformers/all-MiniLM-L6-v2")
EMBED_MAX_TOKENS = 256                  # what all-MiniLM-L6-v2 was trained with (sentence-transformers' cut-off)
# The ONNX copy of the model. Not under AppData: a packaged app (MSIX) writing new folders
# there gets a private copy other programs never see.
# The installed app ships the model inside its own folder, so nothing is downloaded.
_BUNDLED_MODELS = BUNDLE_DIR / "models" if FROZEN else None
MODEL_DIR = Path(os.environ.get("DESKFIND_MODEL_DIR")
                 or (_BUNDLED_MODELS if _BUNDLED_MODELS and _BUNDLED_MODELS.is_dir() else None)
                 or Path.home() / ".cache" / "deskfind" / "models")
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
    "image": {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".heic", ".svg", ".tif", ".tiff"},
    "video": {".mp4", ".mkv", ".mov", ".avi", ".webm", ".wmv", ".m4v"},
    "audio": {".mp3", ".wav", ".m4a", ".flac", ".aac", ".ogg"},
    "archive": {".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz"},
    "installer": {".exe", ".msi"},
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
    # whole-PC scans: operating system, installed software, package managers, caches
    "perflogs", "msocache", "windows.old", "windowsapps", "onedrivetemp",
    "anaconda3", "miniconda3", "pkgs", "envs", "steamapps", "steamlibrary", "xboxgames",
    "epic games", "riot games", "intermediate", "deriveddatacache", "drivers", "inetpub",
    "oraclexe",
}

# Files never worth listing.
SKIP_FILES = {"desktop.ini", "thumbs.db", "ntuser.dat", "ntuser.ini", "ntuser.pol", "iconcache.db"}
SKIP_FILE_PREFIXES = ("~$", ".", "ntuser.dat")

# Never read the contents of likely secrets (they stay findable by name only).
SECRET_EXTS = {".kdbx", ".kdb", ".pem", ".key", ".pfx", ".p12", ".ppk", ".jks", ".keystore", ".gpg"}
SECRET_NAME_PARTS = ("credential", "secret", "password", "passwd", "token", "apikey", "api_key",
                     "private_key", "id_rsa", "id_ed25519", "wallet")

# A folder holding more than this many non-document files of one type is a dataset or a
# cache (cervical_images/000123.bmp...): catalogued, but not embedded one by one.
BULK_THRESHOLD = 200

# Windows attributes for cloud-only placeholders (OneDrive "Files On-Demand").
# Reading such a file forces a download, so we index its name and dates only.
FILE_ATTRIBUTE_OFFLINE = 0x1000
FILE_ATTRIBUTE_RECALL_ON_OPEN = 0x40000
FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS = 0x400000
CLOUD_ATTRS = FILE_ATTRIBUTE_OFFLINE | FILE_ATTRIBUTE_RECALL_ON_OPEN | FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS

# --- Indexing limits --------------------------------------------------------
MAX_FILE_BYTES = 50 * 1024 * 1024      # bigger files: metadata only
MAX_PLAIN_BYTES = 5 * 1024 * 1024      # .txt/.json/.csv/... beyond this: name only (logs, dumps)
MACHINE_FILE_WEIGHT = 0.8               # score factor for files inside installed apps / datasets
MAX_TEXT_CHARS = 2_000_000              # text indexed per file (about 300k words) bounds memory
MAX_TEXT_CHARS = 400_000               # text kept per file
MAX_PDF_PAGES = 300
OCR_MAX_PAGES = 100                     # scanned pages read with Windows OCR per PDF
VISION_URL = "http://localhost:1234/v1" # LM Studio's server; Ollama: http://localhost:11434/v1
VISION_MAX_PAGES = 60                   # handwritten pages transcribed per PDF by `deskfind ocr`
VISION_LOAD_ARGS = ["--gpu", "max", "-c", "4096", "--parallel", "1"]   # lms load: least system RAM

# --- Automatic handwriting OCR (`deskfind ocr auto on`) ------------------------
# The watcher transcribes handwritten scans only while you are away from the PC.
OCR_AUTO_IDLE_MINUTES = 10              # no keyboard/mouse input for this long
OCR_AUTO_LOAD_GB = 5.0                  # free RAM before loading the model: loading it took 3.5 -> 0.8 GB here
OCR_AUTO_RUN_GB = 1.5                   # free RAM needed when the model is already loaded
OCR_AUTO_MIN_GB = 1.0                   # stop (and unload) below this
OCR_AUTO_CHECK_SECONDS = 60             # how often the watcher looks at those conditions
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

# --- Search -----------------------------------------------------------------
RERANK_POOL = 1500        # candidates scored in full per query (from vectors, names, keywords)
FOLD_PER_FOLDER = 3       # listings without a topic show at most this many files per folder

# --- Similar-copy thresholds (MinHash Jaccard / cosine) ----------------------
SAME_CONTENT_JACCARD = 0.90
EDITED_JACCARD = 0.45
RELATED_COSINE = 0.70
MAX_RELATED = 10

# "Look inside" (inside.py): reading a few files completely, on demand
INSIDE_MAX_FILES = 30                   # files looked into at once (a search's best 30)
INSIDE_MAX_PAGES = 1000                 # pages per file
INSIDE_MAX_CHARS = 3_000_000            # text per non-PDF file
INSIDE_CACHE_DAYS = 120                 # page texts not looked at for this long are forgotten
INSIDE_MEANING_PASSAGES = 40            # passages per file compared by meaning when no words match
INSIDE_MEANING_MIN = 0.35               # ...and how close one must be to be shown as "closest"
