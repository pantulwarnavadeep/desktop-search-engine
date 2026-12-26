# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Navadeep Pantulwar
"""deskfind: ask for files on your computer in plain English and find their copies."""
import os as _os
import sys as _sys

__version__ = "0.1.0"

# Started hidden (pythonw at login, Start-Process) there is no console: sys.stdout and
# sys.stderr are None, and anything that touches them crashes before it can be logged.
# Done here, first, so it covers every module and library imported after it.
NO_CONSOLE = _sys.stdout is None or _sys.stderr is None
for _name in ("stdout", "stderr"):
    if getattr(_sys, _name) is None:
        setattr(_sys, _name, open(_os.devnull, "w", encoding="utf-8"))
