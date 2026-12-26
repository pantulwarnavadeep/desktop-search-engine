# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Navadeep Pantulwar
"""deskfind.exe: the command line (console) program of the installed app."""
import sys

from deskfind.cli import main

if __name__ == "__main__":
    sys.exit(main())
