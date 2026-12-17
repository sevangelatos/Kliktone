"""Sidecar JSON storage: ``<stem>.json`` next to each JPEG.

Schema v2 (plan Rev 5 decision 1): ``{"version": 2, "exposure_ev": float,
"wb_gain": [r, g, b], "contrast": int, "shadows": int,
"saturation": int}`` — flat, gains are the source of truth. An optional
``favorite`` bool (plan D1) sits outside the edits and is omitted when
false. Writes are
atomic (tmp + ``os.replace``) and every write is v2; older v2 files missing
``saturation`` load it as 0.

v1 sidecars are NOT migrated and NOT deleted: on load a v1 file is ignored
(defaults returned, no warning) and the first new edit overwrites the path
with v2. A corrupt file is renamed to ``<stem>.json.corrupt`` once and
defaults are returned with a warning for the status bar.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from .pipeline import DEFAULT_EDITS, Edits

SIDECAR_VERSION = 2


def sidecar_path(jpeg_path: str | Path) -> Path:
    p = Path(jpeg_path)
    return p.with_suffix(".json")


def _quarantine(p: Path) -> None:
    """Rename a corrupt sidecar to ``*.json.corrupt`` (once)."""
    corrupt = p.with_suffix(p.suffix + ".corrupt")
    try:
        if corrupt.exists():
            corrupt.unlink()
        os.replace(p, corrupt)
    except OSError:
        pass  # best effort; the warning is what the user sees


def load_full(jpeg_path: str | Path) -> tuple[Edits, bool, str | None]:
    """Return ``(edits, favorite, warning)``. Missing file -> defaults.

    A v1 file is ignored silently (plan: Rev 5 decision 1) and left on disk
    untouched; it is replaced by v2 on the first save. ``favorite`` is the
    plan D1 payload bool outside ``Edits``; absent means False.
    """
    p = sidecar_path(jpeg_path)
    if not p.exists():
        return DEFAULT_EDITS, False, None
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        _quarantine(p)
        return DEFAULT_EDITS, False, f"corrupt sidecar {p.name} renamed to {p.name}.corrupt"
    if not isinstance(raw, dict):
        _quarantine(p)
        return DEFAULT_EDITS, False, f"corrupt sidecar {p.name} renamed to {p.name}.corrupt"

    version = raw.get("version")
    if version == 1:
        # Ignored, not migrated, not deleted (decision 1).
        return DEFAULT_EDITS, False, None
    if version != SIDECAR_VERSION:
        if isinstance(version, int) and version > SIDECAR_VERSION:
            warn = (
                f"sidecar {p.name} has version {version} "
                f"(newer than {SIDECAR_VERSION}); using default edits"
            )
        else:
            warn = (
                f"sidecar {p.name} has unsupported version {version!r}; "
                f"using default edits"
            )
        return DEFAULT_EDITS, False, warn

    try:
        edits = Edits.from_dict(raw)  # unknown keys ignored
    except (TypeError, ValueError):
        _quarantine(p)
        return (
            DEFAULT_EDITS,
            False,
            f"corrupt sidecar {p.name} renamed to {p.name}.corrupt",
        )
    return edits, bool(raw.get("favorite", False)), None


def load(jpeg_path: str | Path) -> tuple[Edits, str | None]:
    """Return ``(edits, warning)``; see :func:`load_full` for the favorite."""
    edits, _favorite, warn = load_full(jpeg_path)
    return edits, warn


def save(jpeg_path: str | Path, edits: Edits, favorite: bool = False) -> Path:
    """Atomically write the v2 sidecar; returns the sidecar path.

    The ``favorite`` key is omitted when False so old payloads stay minimal.
    """
    p = sidecar_path(jpeg_path)
    payload = {"version": SIDECAR_VERSION, **edits.to_dict()}
    if favorite:
        payload["favorite"] = True
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, p)
    return p