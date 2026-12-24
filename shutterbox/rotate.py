"""Rotate by composing the EXIF Orientation tag (plan decision 7).

Pixels are untouched: a rotation only rewrites the tag, and every decode
path (pipeline.load_jpeg, thumbnails, export) bakes orientation at read
time. The four orientations form a cyclic group under 90-degree
composition, so the inverse of a rotation restores the original tag; that
is why rotation lives in no sidecar, no undo stack and no copy/paste.

exiftool spelling: ``-Orientation=1`` is misread by this build (writes 3);
the ``#=`` numeric spelling writes the intended value (see exporter's
_metadata_pass note). Note the ``=``: ``-Orientation#6`` without it is an
invalid tag name and silently changes nothing while exiting 0.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from PIL import Image

from . import meta
from . import runtime

ORIENTATION_TAG = 274

# +90 degrees clockwise / counter-clockwise composition of the four
# orientations, as the group product requires (1=upright, 6=90 CW,
# 3=180, 8=90 CCW).
ROTATE_RIGHT = {1: 6, 6: 3, 3: 8, 8: 1}
ROTATE_LEFT = {1: 8, 8: 3, 3: 6, 6: 1}


class RotateError(RuntimeError):
    """Raised when the Orientation tag cannot be composed."""


def current_orientation(path: str | Path) -> int:
    """Stored Orientation value; a file with no tag is treated as 1.

    Header-only piexif read first; the PIL exif read stays as the fallback
    for files piexif cannot parse.
    """
    value = meta.orientation(path)
    if value is None:
        with Image.open(path) as im:
            value = im.getexif().get(ORIENTATION_TAG)
        return int(value) if value else 1
    return value


def composed_orientation(path: str | Path, direction: str) -> int:
    """Orientation value after rotating ``direction`` ("left"/"right").

    Raises RotateError for orientations outside the quarter-turn group -
    the mirrored ones (2, 4, 5, 7) and malformed values - so callers report
    on the status bar instead of leaking a KeyError.
    """
    table = ROTATE_RIGHT if direction == "right" else ROTATE_LEFT
    value = current_orientation(path)
    if value not in table:
        raise RotateError(f"cannot rotate file with orientation {value}")
    return table[value]


def rotate_file(path: str | Path, direction: str) -> int:
    """Rewrite the Orientation tag one quarter-turn; returns the new value.

    Raises RotateError when exiftool is missing or the rewrite fails; the
    file is left untouched in both cases.
    """
    path = Path(path)
    if direction not in ("left", "right"):
        raise RotateError(f"unknown rotation direction {direction!r}")
    if shutil.which("exiftool") is None:
        raise RotateError("exiftool not found on PATH: rotate is unavailable")
    new = composed_orientation(path, direction)
    proc = subprocess.run(
        [
            "exiftool",
            "-overwrite_original",
            f"-Orientation#={new}",
            f"-XMP-tiff:Orientation#={new}",
            # Write target: the real path, never the 8.3 short name -
            # exiftool would rename the file to the literal short name
            # (see runtime.short_path).
            str(path),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        **runtime.no_window(),
    )
    if proc.returncode != 0:
        detail = proc.stderr.strip() or "exiftool failed"
        hint = runtime.path_problem(path)
        if hint:
            detail = f"{detail} ({hint})"
        raise RotateError(f"cannot rotate {path.name}: {detail}")
    return new
