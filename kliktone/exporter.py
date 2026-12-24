"""Export: full-res render with edits, optional downscale, encode, metadata pass.

Pipeline per image: load JPEG (orientation baked) -> linearise -> render
with the sidecar edits -> optional LANCZOS downscale in sRGB (never
upscale) -> encode (JPEG q90 / HEIC q50 defaults) to a tmp file + rename
-> exiftool metadata pass (``-TagsFromFile src -all:all``, orientation
overridden to 1 plus XMP rotation tags, dimension tags
updated, MakerNotes carried) -> mtime/atime set from the EXIF
capture time (helper adapted from downscale_heic.py, which itself honours
UTC offsets carried by the EXIF time).

exiftool is required: checked at startup (app.py) and again here so a
missing binary fails cleanly with no partial file.

With ``passthrough=True``, an unedited JPEG (default sidecar edits, JPEG
format, no downscale) is copied byte-for-byte instead of re-encoded:
faster and lossless. The mtime is stamped from the piexif capture time
when present, else the source mtime is kept; exiftool is never spawned
for the copy itself (but the startup check above still applies).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path

import numpy as np
from PIL import Image

import pillow_heif

# A bare import registers only the opener on this pillow-heif version;
# the HEIF *saver* needs an explicit registration call.
pillow_heif.register_heif_opener()

from . import meta
from . import runtime
from .pipeline import Edits, linearise, load_jpeg, render
from .sidecar import load as load_sidecar

JPEG_DEFAULT_QUALITY = 90
HEIC_DEFAULT_QUALITY = 50
PRESET_CAPS = {"Original": None, "6000": 6000, "4096": 4096, "2048": 2048, "1024": 1024}

CAPTURE_TAGS = ("DateTimeOriginal", "CreateDate", "DateTime")


class ExportError(RuntimeError):
    """Raised when an export cannot be completed."""


def exiftool_available() -> bool:
    return shutil.which("exiftool") is not None


def capture_time(path: str | Path) -> float | None:
    """Return the capture time from EXIF as an epoch timestamp, or None.

    Header-only piexif read first; the exiftool pass below stays as the
    fallback for files piexif cannot parse. Times with a UTC offset are
    exact; naive times are interpreted in the local timezone. Subprocess
    errors propagate - exiftool is required for the metadata copy anyway.
    """
    value = meta.capture_time(path)
    if value is not None:
        return value
    out = subprocess.run(
        ["exiftool", "-s", "-s", "-s"]
        + [f"-{t}" for t in CAPTURE_TAGS]
        + [runtime.short_path(path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
        **runtime.no_window(),
    ).stdout.splitlines()
    for value in out:
        value = value.strip()
        if not value:
            continue
        parsed = meta.parse_capture_time(value)
        if parsed is not None:
            return parsed
    return None


def capture_times_batch(paths) -> list[float | None]:
    """Capture times: header-only piexif pass, exiftool for the misses.

    piexif reads the APP1 segment per file without spawning a process, so
    the common case costs a small file read. Files it cannot parse fall
    back to ONE exiftool call over just those paths;
    ``exiftool -j`` emits a JSON array in argument order and echoes the
    given path in SourceFile, so results are matched back by exact source
    path (separator-normalised; basename fallback). Paths are passed as
    8.3 short names on Windows where the long name escapes the system
    code page (runtime.short_path - reads only). A missing or failing
    exiftool leaves the misses as None instead of raising: the list sort
    tolerates that.
    Returns a list aligned with ``paths``; None where no capture tag is
    present or unparseable.
    """
    paths = [Path(p) for p in paths]
    if not paths:
        return []
    results = [meta.capture_time(p) for p in paths]
    misses = [i for i, r in enumerate(results) if r is None]
    if not misses:
        return results
    try:
        proc = subprocess.run(
            ["exiftool", "-j", *[f"-{t}" for t in CAPTURE_TAGS]]
            + [runtime.short_path(paths[i]) for i in misses],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
            **runtime.no_window(),
        )
    except (OSError, subprocess.SubprocessError):
        return results
    try:
        entries = json.loads(proc.stdout)
    except ValueError:  # malformed or truncated JSON: leave the misses None
        return results
    by_source: dict[str, float | None] = {}
    by_name: dict[str, float | None] = {}
    for entry in entries:
        src = str(entry.get("SourceFile", ""))
        value = None
        for tag in CAPTURE_TAGS:
            raw = entry.get(tag)
            if isinstance(raw, str):
                value = meta.parse_capture_time(raw)
                if value is not None:
                    break
        by_source[runtime.match_key(src)] = value
        by_name.setdefault(Path(src).name, value)

    # The basename fallback can only disambiguate a basename that is
    # unique among the requested paths; for duplicates the SourceFile
    # echo is the only reliable key, so let ambiguous names fall through
    # to None instead of guessing (a misattributed capture time is worse
    # than a missing one).
    name_counts: dict[str, int] = {}
    for p in paths:
        name_counts[p.name] = name_counts.get(p.name, 0) + 1

    def lookup(p: Path) -> float | None:
        # exiftool echoes the argument in SourceFile (on Windows that is
        # the 8.3 short name we passed, with forward slashes), so match
        # the normalised path first; the basename map stays a fallback
        # for paths exiftool normalises differently.
        key = runtime.match_key(str(p))
        if key in by_source:
            return by_source[key]
        short = runtime.match_key(runtime.short_path(p))
        if short != key and short in by_source:
            return by_source[short]
        return by_name.get(p.name) if name_counts.get(p.name) == 1 else None

    for i in misses:
        results[i] = lookup(paths[i])
    return results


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


def resolve_destination(dst_dir: Path, filename: str, overwrite: bool = False) -> Path:
    """Target path for an export: overwrite the exact name, else de-collide.

    With ``overwrite`` the destination keeps ``filename`` and any existing
    file there is replaced -- the caller's explicit overwrite request. The
    default (False) keeps the historic behaviour of adding a -2, -3, ...
    suffix so an existing file is never clobbered.
    """
    target = dst_dir / filename
    return target if overwrite else collision_path(target)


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
    the intended 1 (verified: PIL reads back 1). The XMP rotation tags are
    overridden here by the same numeric spelling.
    """
    cmd = [
        "exiftool",
        "-overwrite_original",
        "-TagsFromFile",
        runtime.short_path(src),  # read side: 8.3 name is safe on Windows
        "-all:all",
        "-Orientation#=1",
        "-XMP-tiff:Orientation#=1",
        f"-EXIF:PixelXDimension={w}",
        f"-EXIF:PixelYDimension={h}",
        f"-XMP-tiff:ImageWidth={w}",
        f"-XMP-tiff:ImageHeight={h}",
        str(dst),  # write side: never the short name (runtime.short_path)
    ]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        **runtime.no_window(),
    )
    if proc.returncode != 0:
        dst.unlink(missing_ok=True)
        detail = proc.stderr.strip() or "exiftool failed"
        hint = runtime.path_problem(src) or runtime.path_problem(dst)
        if hint:
            detail = f"{detail} ({hint})"
        raise ExportError(f"exiftool metadata pass failed: {detail}")


def _passthrough_copy(src: Path, dst_dir: Path, overwrite: bool = False) -> Path:
    """Byte-for-byte copy of an unedited JPEG (no re-encode).

    The destination mtime is stamped from the capture time when the header
    carries one — piexif read only, because spawning exiftool per file
    would defeat the point of passthrough; otherwise the source mtime is
    kept (copy2). Same .part + replace atomicity as _encode. With
    ``overwrite`` an existing destination is replaced, not suffixed.
    """
    dst = resolve_destination(dst_dir, f"{src.stem}.jpg", overwrite)
    fd, tmp = tempfile.mkstemp(dir=str(dst_dir), suffix=".part")
    os.close(fd)
    try:
        shutil.copy2(src, tmp)
        ts = meta.capture_time(src)
        if ts is not None:
            os.utime(tmp, (ts, ts))
        os.replace(tmp, dst)
    except Exception as exc:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise ExportError(f"cannot copy {src.name}: {exc}") from exc
    return dst


def export(
    src: str | Path,
    dst_dir: str | Path,
    fmt: str = "JPEG",
    quality: int | None = None,
    downscale_on: bool = False,
    cap: int | None = None,
    passthrough: bool = False,
    overwrite: bool = False,
    on_sidecar_warning: Callable[[str], None] | None = None,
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
    if _warn and on_sidecar_warning is not None:
        on_sidecar_warning(_warn)
    if (
        passthrough
        and fmt == "JPEG"
        and not downscale_on
        and src.suffix.lower() in (".jpg", ".jpeg")
        and edits.is_default()
    ):
        # Unedited JPEG: copy the bytes instead of re-encoding (faster and
        # lossless). Non-JPEG sources (a HEIC in a mixed folder) fall
        # through to the normal path — a byte copy into .jpg would be
        # unviewable.
        return _passthrough_copy(src, dst_dir, overwrite)
    try:
        arr = rendered_array(src, edits)
    except Exception as exc:
        raise ExportError(f"cannot render {src.name}: {exc}") from exc
    if downscale_on:
        arr = downscale(arr, cap)
    if quality is None:
        quality = HEIC_DEFAULT_QUALITY if fmt == "HEIC" else JPEG_DEFAULT_QUALITY
    ext = ".heic" if fmt == "HEIC" else ".jpg"
    dst = resolve_destination(dst_dir, f"{src.stem}{ext}", overwrite)

    try:
        _encode(arr, dst, fmt, quality)
    except ExportError:
        raise
    except Exception as exc:
        raise ExportError(f"cannot encode {dst.name}: {exc}") from exc
    h, w = arr.shape[:2]
    _metadata_pass(dst, src, w, h)

    try:
        ts = capture_time(src)
        if ts is not None:
            os.utime(dst, (ts, ts))
    except Exception:
        # the file is already written and metadata-complete: a failed
        # stamp must not fail the export or invite a retry duplicate
        pass
    return dst
