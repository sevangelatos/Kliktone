"""Header-only EXIF reads (orientation, capture time) via piexif.

piexif parses the APP1 segment without decoding pixels or spawning
exiftool, so per-file metadata the list and the rotate command need costs
a small file read instead of a decode or a subprocess. Readers keep their
old heavy path as a fallback for files piexif cannot parse.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import piexif

# Capture tags in the order the exiftool fallback reports them; piexif
# names: DateTimeOriginal and DateTimeDigitized live in the Exif IFD,
# DateTime in the 0th IFD.
_CAPTURE_EXIF_TAGS = (
    piexif.ExifIFD.DateTimeOriginal,
    piexif.ExifIFD.DateTimeDigitized,
)
_CAPTURE_0TH_TAGS = (piexif.ImageIFD.DateTime,)
TIME_FORMATS = (
    "%Y:%m:%d %H:%M:%S%z",
    "%Y:%m:%d %H:%M:%S.%f%z",
    "%Y:%m:%d %H:%M:%S",
    "%Y:%m:%d %H:%M:%S.%f",
)


def parse_capture_time(raw: str | bytes) -> float | None:
    """EXIF datetime string to an epoch timestamp, or None.

    Unparseable input - a wrong type, or a date outside the platform's
    timestamp range - also yields None rather than raising.
    """
    try:
        if isinstance(raw, bytes):
            raw = raw.decode("ascii", "replace")
        raw = raw.strip("\x00 ").strip()
    except AttributeError:
        return None
    if not raw:
        return None
    for fmt in TIME_FORMATS:
        try:
            return datetime.strptime(raw, fmt).timestamp()
        except (ValueError, OverflowError, OSError):
            continue
    return None


def read(path: str | Path) -> dict | None:
    """piexif dict for the file, or None when it cannot be parsed."""
    try:
        return piexif.load(str(path))
    except Exception:
        return None


def orientation(path: str | Path) -> int | None:
    """Stored Orientation value; None when the file does not parse.

    A file that parses without the tag yields 1 (the upright default),
    matching the exiftool and PIL readers.
    """
    d = read(path)
    if d is None:
        return None
    return int(d.get("0th", {}).get(piexif.ImageIFD.Orientation, 1))


def capture_time(path: str | Path) -> float | None:
    """Capture time from EXIF as an epoch timestamp, or None."""
    d = read(path)
    if d is None:
        return None
    for tag in _CAPTURE_EXIF_TAGS:
        value = parse_capture_time(d.get("Exif", {}).get(tag, b""))
        if value is not None:
            return value
    for tag in _CAPTURE_0TH_TAGS:
        value = parse_capture_time(d.get("0th", {}).get(tag, b""))
        if value is not None:
            return value
    return None
