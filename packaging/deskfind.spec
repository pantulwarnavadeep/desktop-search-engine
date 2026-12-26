# -*- mode: python ; coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Navadeep Pantulwar
"""PyInstaller recipe: one folder with deskfind-app.exe (tray, no console) and deskfind.exe (CLI).

Run through packaging/build.py, which sets DESKFIND_BUNDLE_MODEL and DESKFIND_ICON.
"""
import os
from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules

HERE = Path(SPECPATH)
ROOT = HERE.parent
MODEL = Path(os.environ["DESKFIND_BUNDLE_MODEL"])
ICON = os.environ.get("DESKFIND_ICON")
MODEL_NAME = "sentence-transformers--all-MiniLM-L6-v2"
VOICE = Path(os.environ["DESKFIND_BUNDLE_VOICE"])          # Whisper base on ONNX (deskfind voice convert)

hidden = collect_submodules("deskfind") + collect_submodules("winrt") + ["pyaudio"]
# In the shared global site-packages but never used by the app (it runs the model on ONNX Runtime).
excludes = ["torch", "torchvision", "torchaudio", "transformers", "sentence_transformers", "tensorflow", "keras",
            "jax", "sklearn", "pandas", "matplotlib", "IPython", "jupyter", "notebook", "nbformat", "librosa",
            "numba", "llvmlite", "cv2", "tkinter", "onnx", "pytest", "sympy", "triton",
            # the app ships its model, so the Hugging Face client and all it pulls in are not needed
            "huggingface_hub", "fsspec", "pyarrow", "pydantic", "pydantic_core", "fastapi", "starlette", "jinja2",
            "safetensors", "requests", "urllib3", "yaml", "cryptography", "setuptools", "pkg_resources",
            # optional extras of tqdm / datasketch / pymupdf that deskfind never touches
            "ipywidgets", "ipykernel", "IPython", "jupyter_client", "jupyter_core", "comm", "zmq", "tornado",
            "debugpy", "pydevd", "pygments", "pymongo", "motor", "redis", "cassandra", "aiohttp",
            "pymupdf.layout", "pymupdf4llm", "pymupdf.mupdf_devel",
            # deskfind computes MinHash itself (features.py); datasketch would bring scipy (~75 MB)
            "datasketch", "scipy",
            "PySide6.QtQml", "PySide6.QtQuick", "PySide6.QtQuickWidgets", "PySide6.QtPdf", "PySide6.QtPdfWidgets",
            "PySide6.QtOpenGL", "PySide6.QtOpenGLWidgets", "PySide6.QtSql", "PySide6.QtTest", "PySide6.QtXml",
            "PySide6.QtConcurrent", "PySide6.QtDBus", "PySide6.QtDesigner", "PySide6.QtHelp", "PySide6.QtUiTools",
            "PySide6.QtSvg", "PySide6.QtSvgWidgets", "PySide6.QtPrintSupport"]
datas = [(str(MODEL / "model.onnx"), f"models/{MODEL_NAME}"),
         (str(MODEL / "tokenizer.json"), f"models/{MODEL_NAME}"),
         (str(ROOT / "LICENSE"), ".")]
datas += [(str(f), f"models/{VOICE.name}") for f in sorted(VOICE.iterdir()) if f.is_file()]


def analyse(script):
    return Analysis([str(HERE / script)], pathex=[str(ROOT)], hiddenimports=hidden, excludes=excludes,
                    datas=datas, noarchive=False)


app = analyse("deskfind_app.py")
cli = analyse("deskfind_cli.py")


# Files the dependencies carry but deskfind never loads.
DROP = ("pymupdf/layout/", "pymupdf/mupdf-devel/", "PIL/_avif", "PySide6/translations/", "PySide6/opengl32sw.dll",
        "PySide6/plugins/tls/", "PySide6/plugins/networkinformation/", "PySide6/plugins/generic/")


def keep(toc):
    return [entry for entry in toc if not entry[0].replace("\\", "/").startswith(DROP)]


for a in (app, cli):
    a.datas, a.binaries = keep(a.datas), keep(a.binaries)


def exe(a, name, console):
    return EXE(PYZ(a.pure), a.scripts, [], exclude_binaries=True, name=name, console=console,
               icon=ICON, upx=False, version=os.environ.get("DESKFIND_VERSION_FILE"))


COLLECT(exe(app, "deskfind-app", console=False), app.binaries, app.datas,
        exe(cli, "deskfind", console=True), cli.binaries, cli.datas,
        name="deskfind", upx=False)
