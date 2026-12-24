"""Kliktone entry point.

Usage: ``uv run kliktone [DIR]`` or ``python -m kliktone [DIR]``.
The real assembly lives in :mod:`kliktone.app`; this module only exists
so ``python -m kliktone`` works.
"""

from __future__ import annotations

import sys

from .app import main

if __name__ == "__main__":
    sys.exit(main())
