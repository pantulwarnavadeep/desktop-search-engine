# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Navadeep Pantulwar
"""Where Desktop, Downloads... really are, and which drives make up "the whole PC".

Known folders are asked from Windows (SHGetKnownFolderPath) because they are often
redirected, e.g. Desktop -> C:\\Users\\me\\OneDrive\\Pictures\\Desktop.
"""
from __future__ import annotations

import os
import string
import sys
import uuid
from pathlib import Path

KNOWN_FOLDER_IDS = {
    "desktop": "B4BFCC3A-DB2C-424C-B029-7FE99A87C641",
    "downloads": "374DE290-123F-4565-9164-39C4925E467B",
    "documents": "FDD39AD0-238F-46AF-ADB4-6C85480369C7",
    "pictures": "33E28130-4E1E-4676-835A-98395C3BC3BB",
    "music": "4BD8D571-6D19-48D3-BE97-422220080E43",
    "videos": "18989B1D-99B5-455B-841C-AB7C74E4DDFC",
}
ALIASES = {"download": "downloads", "docs": "documents", "document": "documents", "photos": "pictures",
           "video": "videos", "desk top": "desktop"}

_override: dict[str, str] | None = None


def _windows_known_folder(guid: str) -> str | None:
    import ctypes
    from ctypes import wintypes

    class GUID(ctypes.Structure):
        _fields_ = [("data", ctypes.c_byte * 16)]

    g = GUID()
    ctypes.memmove(g.data, uuid.UUID(guid).bytes_le, 16)
    out = ctypes.c_wchar_p()
    shell32 = ctypes.windll.shell32
    shell32.SHGetKnownFolderPath.argtypes = [ctypes.POINTER(GUID), wintypes.DWORD, wintypes.HANDLE,
                                             ctypes.POINTER(ctypes.c_wchar_p)]
    if shell32.SHGetKnownFolderPath(ctypes.byref(g), 0, None, ctypes.byref(out)) != 0:
        return None
    try:
        return out.value
    finally:
        ctypes.windll.ole32.CoTaskMemFree(out)


def known_folders() -> dict[str, str]:
    if _override is not None:
        return dict(_override)
    found: dict[str, str] = {}
    for name, guid in KNOWN_FOLDER_IDS.items():
        path = None
        if sys.platform == "win32":
            try:
                path = _windows_known_folder(guid)
            except Exception:
                path = None
        path = path or str(Path.home() / name.capitalize())
        if os.path.isdir(path):
            found[name] = path
    if os.environ.get("OneDrive") and os.path.isdir(os.environ["OneDrive"]):
        found["onedrive"] = os.environ["OneDrive"]
    return found


def set_known_folders(mapping: dict[str, str] | None) -> None:
    """Tests point 'desktop' etc. at temporary folders."""
    global _override
    _override = mapping


def canonical(word: str) -> str:
    w = word.lower().strip()
    return ALIASES.get(w, w)


def fixed_drives() -> list[str]:
    """Local hard drives (not USB sticks, network shares or DVDs)."""
    if sys.platform != "win32":
        return ["/"]
    import ctypes

    kernel32 = ctypes.windll.kernel32
    mask = kernel32.GetLogicalDrives()
    drives = []
    for i, letter in enumerate(string.ascii_uppercase):
        if mask & (1 << i):
            root = f"{letter}:\\"
            if kernel32.GetDriveTypeW(ctypes.c_wchar_p(root)) == 3:     # DRIVE_FIXED
                drives.append(root)
    return drives


def pretty(path: str) -> str:
    """'C:\\Users\\me\\OneDrive\\Pictures\\Desktop\\Sem3' -> 'Desktop > Sem3'."""
    best = None
    low = path.lower().rstrip("\\/")
    for name, base in known_folders().items():
        b = base.lower().rstrip("\\/")
        if (low == b or low.startswith(b + "\\") or low.startswith(b + "/")) and (best is None or len(b) > len(best[1])):
            best = (name, b, base)
    if not best:
        return path
    rest = path[len(best[2].rstrip("\\/")):].strip("\\/")
    parts = [best[0].capitalize()] + [p for p in rest.replace("/", "\\").split("\\") if p]
    return " > ".join(parts)
