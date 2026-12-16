"""Sidecar JSON storage: ``<stem>.json`` next to each JPEG.

Schema: ``{"version": 1, "edits": {...}}``. Writes are atomic (tmp +
``os.replace``). A corrupt file is renamed to ``<stem>.json.corrupt`` once
and defaults are returned with a warning for the status bar.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from .pipeline import DEFAULT_EDITS, Edits

SIDECAR_VERSION = 1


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


def load(jpeg_path: str | Path) -> tuple[Edits, str | None]:
    """Return ``(edits, warning)``. Missing file -> defaults, no warning."""
    p = sidecar_path(jpeg_path)
    if not p.exists():
        return DEFAULT_EDITS, None
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        _quarantine(p)
        return DEFAULT_EDITS, f"corrupt sidecar {p.name} renamed to {p.name}.corrupt"
    if not isinstance(raw, dict):
        _quarantine(p)
        return DEFAULT_EDITS, f"corrupt sidecar {p.name} renamed to {p.name}.corrupt"

    version = raw.get("version")
    if version != SIDECAR_VERSION:
        # Plan: unknown version > 1 -> warn + defaults (file is left intact).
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
        return DEFAULT_EDITS, warn

    edits_raw = raw.get("edits")
    if not isinstance(edits_raw, dict):
        _quarantine(p)
        return DEFAULT_EDITS, f"corrupt sidecar {p.name} renamed to {p.name}.corrupt"
    try:
        return Edits.from_dict(edits_raw), None  # unknown keys ignored
    except (TypeError, ValueError):
        _quarantine(p)
        return DEFAULT_EDITS, f"corrupt sidecar {p.name} renamed to {p.name}.corrupt"


def save(jpeg_path: str | Path, edits: Edits) -> Path:
    """Atomically write the sidecar; returns the sidecar path."""
    p = sidecar_path(jpeg_path)
    payload = {"version": SIDECAR_VERSION, "edits": edits.to_dict()}
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, p)
    return p
