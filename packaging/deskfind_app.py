# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Navadeep Pantulwar
"""deskfind-app.exe: the tray app (no console window). Started with no arguments it opens the app."""
import sys

from deskfind.cli import main

if __name__ == "__main__":
    args = sys.argv[1:]
    if not [a for a in args if not a.startswith("-")]:          # no command given: the tray app
        args = [*args, "tray"]
    sys.exit(main(args))
