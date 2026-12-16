"""Export: full-res render with edits, optional downscale, encode, metadata pass.

Pipeline per image: load JPEG (orientation baked) -> linearise -> render
with the sidecar edits -> optional LANCZOS downscale in sRGB (never
upscale) -> encode (JPEG q90 / HEIC q50 defaults) to a tmp file + rename
-> exiftool metadata pass (``-TagsFromFile src -all:all``, orientation
overridden to 1 plus XMP rotation tags per Probe 5, dimension tags
updated, MakerNotes carried per Probe 2) -> mtime/atime set from the EXIF
capture time (helper adapted from downscale_heic.py, which itself honours
UTC offsets carried by the EXIF time).

exiftool is required: checked at startup (app.py) and again here so a
missing binary fails cleanly with no partial file.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path

import numpy as np
from PIL import Image

import pillow_heif

# A bare import registers only the opener on this pillow-heif version;
# the HEIF *saver* needs an explicit registration call.
pillow_heif.register_heif_opener()

from .pipeline import Edits, linearise, load_jpeg, render
from .sidecar import load as load_sidecar

JPEG_DEFAULT_QUALITY = 90
HEIC_DEFAULT_QUALITY = 50
PRESET_CAPS = {"Original": None, "6000": 6000, "4096": 4096, "2048": 2048, "1024": 1024}

CAPTURE_TAGS = ("DateTimeOriginal", "CreateDate", "DateTime")
TIME_FORMATS = (
    "%Y:%m:%d %H:%M:%S%z",
    "%Y:%m:%d %H:%M:%S.%f%z",
    "%Y:%m:%d %H:%M:%S",
    "%Y:%m:%d %H:%M:%S.%f",
)


class ExportError(RuntimeError):
    """Raised when an export cannot be completed."""


def exiftool_available() -> bool:
    return shutil.which("exiftool") is not None


def capture_time(path: str | Path) -> float | None:
    """Return the capture time from EXIF as an epoch timestamp, or None.

    Adapted from downscale_heic.py (same tag order, same time formats):
    times with a UTC offset are exact; naive times are interpreted in the
    local timezone. Subprocess errors propagate - exiftool is required for
    the metadata copy anyway.
    """
    out = subprocess.run(
        ["exiftool", "-s", "-s", "-s"]
        + [f"-{t}" for t in CAPTURE_TAGS]
        + [str(path)],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    for value in out:
        value = value.strip()
        if not value:
            continue
        for fmt in TIME_FORMATS:
            try:
                return datetime.strptime(value, fmt).timestamp()
            except ValueError:
                continue
        return None
    return None


def rendered_array(src: str | Path, edits: Edits) -> np.ndarray:
    return render(linearise(load_jpeg(src)), edits)


def downscale(arr: np.ndarray, cap: int | None) -> np.ndarray:
    """LANCZOS downscale in sRGB so the longest side is <= cap; never upscale."""
    if not cap or cap <= 0:
        return arr
    h, w = arr.shape[:2]
    longest = max(w, h)
    if longest <= cap:
        return arr
    scale = cap / longest
    new_w, new_h = max(1, round(w * scale)), max(1, round(h * scale))
    return np.array(
        Image.fromarray(arr).resize((new_w, new_h), Image.LANCZOS), dtype=np.uint8
    )


def collision_path(path: Path) -> Path:
    """stem, stem-2, stem-3, ... until unused."""
    if not path.exists():
        return path
    n = 2
    while True:
        cand = path.with_name(f"{path.stem}-{n}{path.suffix}")
        if not cand.exists():
            return cand
        n += 1


def _encode(arr: np.ndarray, dst: Path, fmt: str, quality: int) -> None:
    img = Image.fromarray(arr)
    fd, tmp = tempfile.mkstemp(dir=str(dst.parent), suffix=".part")
    os.close(fd)
    try:
        if fmt == "HEIC":
            img.save(tmp, "HEIF", quality=quality)
        else:
            img.save(tmp, "JPEG", quality=quality)
        os.replace(tmp, dst)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _metadata_pass(dst: Path, src: Path, w: int, h: int) -> None:
    """Copy all metadata from src, bake orientation, fix dimensions.

    NOTE: this exiftool build misinterprets ``-Orientation=1`` and writes
    value 3 (verified: PIL reads back 3). The ``#`` numeric spelling writes
    the intended 1 (verified: PIL reads back 1). Probe 5's XMP rotation
    tags are overridden here by the same numeric spelling.
    """
    cmd = [
        "exiftool",
        "-overwrite_original",
        "-TagsFromFile",
        str(src),
        "-all:all",
        "-Orientation#=1",
        "-XMP-tiff:Orientation#=1",
        f"-EXIF:PixelXDimension={w}",
        f"-EXIF:PixelYDimension={h}",
        f"-XMP-tiff:ImageWidth={w}",
        f"-XMP-tiff:ImageHeight={h}",
        str(dst),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        dst.unlink(missing_ok=True)
        raise ExportError(f"exiftool metadata pass failed: {proc.stderr.strip()}")


def export(
    src: str | Path,
    dst_dir: str | Path,
    fmt: str = "JPEG",
    quality: int | None = None,
    downscale_on: bool = False,
    cap: int | None = None,
) -> Path:
    """Export one image; returns the written path. Raises ExportError."""
    if not exiftool_available():
        raise ExportError(
            "exiftool not found on PATH: export is unavailable "
            "(install exiftool and retry)"
        )
    src = Path(src)
    if not src.exists():
        raise ExportError(f"cannot export {src.name}: no such file")
    dst_dir = Path(dst_dir)
    try:
        dst_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ExportError(f"cannot create destination {dst_dir}: {exc}") from exc

    edits, _warn = load_sidecar(src)
    try:
        arr = rendered_array(src, edits)
    except Exception as exc:
        raise ExportError(f"cannot render {src.name}: {exc}") from exc
    if downscale_on:
        arr = downscale(arr, cap)
    if quality is None:
        quality = HEIC_DEFAULT_QUALITY if fmt == "HEIC" else JPEG_DEFAULT_QUALITY
    ext = ".heic" if fmt == "HEIC" else ".jpg"
    dst = collision_path(dst_dir / f"{src.stem}{ext}")

    try:
        _encode(arr, dst, fmt, quality)
    except ExportError:
        raise
    except Exception as exc:
        raise ExportError(f"cannot encode {dst.name}: {exc}") from exc
    h, w = arr.shape[:2]
    _metadata_pass(dst, src, w, h)

    ts = capture_time(src)
    if ts is not None:
        os.utime(dst, (ts, ts))
    return dst
