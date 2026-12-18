"""Process-startup environment fixes (frozen builds, dev checkouts).

exiftool is invoked as a bare command name everywhere it is used
(exporter, rotate), so all that matters is that the directory holding
exiftool is on PATH when the process starts. The ExifTool Windows
distribution is self-contained (exiftool.exe + exiftool_files/ next to
it), so putting that directory on PATH is enough.

Frozen builds ship the distribution inside the app folder (see
Shutterbox.spec); development checkouts fall back to the repo's
third_party/exiftool when exiftool is not already installed on PATH.
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

# Where the ExifTool Windows distribution lives, relative to an app root.
_VENDOR_DIR = Path("third_party") / "exiftool"


def _app_roots() -> list[Path]:
    """Directories that may hold a bundled exiftool distribution."""
    roots: list[Path] = []
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        roots.append(exe_dir)
        # PyInstaller 6 onedir keeps payloads in _internal/ beside the exe.
        roots.append(exe_dir / "_internal")
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            roots.append(Path(meipass))
    else:
        # Development checkout: runtime.py sits in <repo>/shutterbox/.
        roots.append(Path(__file__).resolve().parents[1])
    return roots


def prepare() -> None:
    """Put a bundled exiftool on PATH when none is installed.

    No-op when ``exiftool`` already resolves; safe to call repeatedly.
    """
    if shutil.which("exiftool") is not None:
        return
    for root in _app_roots():
        cand = root / _VENDOR_DIR
        if (cand / "exiftool.exe").is_file():
            os.environ["PATH"] = f"{cand}{os.pathsep}{os.environ.get('PATH', '')}"
            return
