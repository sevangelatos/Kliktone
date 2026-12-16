"""Shutterbox entry point.

Usage: ``uv run shutterbox [DIR]`` or ``python -m shutterbox [DIR]``.
The real assembly lives in :mod:`shutterbox.app`; this module only exists
so ``python -m shutterbox`` works.
"""

from __future__ import annotations

import sys

from .app import main

if __name__ == "__main__":
    sys.exit(main())
