"""Entry script for the frozen (PyInstaller) build.

``pyinstaller Shutterbox.spec`` analyses this as the program entry point;
it is equivalent to ``python -m shutterbox``. It lives at the repo root so
the spec has a plain script to work from.
"""

from __future__ import annotations

import sys

from shutterbox.app import main

if __name__ == "__main__":
    sys.exit(main())
