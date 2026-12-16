"""Loads the vendored Tabler SVG icons as cached QIcons.

Qt renders SVG icons through the QtSvg icon engine (verified in Probe 4:
pyside6-essentials provides it). Icons are drawn at the size requested by
the widget; the source SVGs are 24x24 line glyphs.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtGui import QIcon

_ICON_DIR = Path(__file__).parent / "icons"
_CACHE: dict[str, QIcon] = {}


def icon(name: str) -> QIcon:
    """Return the cached QIcon for a vendored glyph name."""
    cached = _CACHE.get(name)
    if cached is not None:
        return cached
    path = _ICON_DIR / f"{name}.svg"
    if not path.exists():
        raise FileNotFoundError(f"unknown icon {name!r}")
    qicon = QIcon(str(path))
    _CACHE[name] = qicon
    return qicon


def available_icons() -> tuple[str, ...]:
    return tuple(sorted(p.stem for p in _ICON_DIR.glob("*.svg")))
