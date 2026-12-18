"""Loads the vendored Tabler SVG icons as palette-aware cached QIcons.

The vendored glyphs draw with ``currentColor``, which Qt's SVG icon engine
does not resolve from the widget palette. ``PaletteSvgIconEngine`` (ported
from the mask_editor project in the same workspace) substitutes the colour
with the palette's ButtonText, honouring the Disabled colour group, so the
glyphs follow the system palette in dark mode (plan decision 18). Call
``refresh()`` on PaletteChange/StyleChange and re-set the icons on widgets;
cached QIcons keep the palette they were built with.
"""

from __future__ import annotations

import sys
from pathlib import Path

from PySide6.QtCore import QByteArray, QRect, QRectF, QSize, Qt
from PySide6.QtGui import QIcon, QIconEngine, QPainter, QPalette, QPixmap
from PySide6.QtWidgets import QApplication
from PySide6.QtSvg import QSvgRenderer

def _resolve_icon_dir() -> Path:
    """Directory holding the vendored SVG glyphs.

    In a development checkout the glyphs sit beside this module. PyInstaller
    packs the ``shutterbox`` package into its archive, so in a frozen build the
    data may live under ``sys._MEIPASS`` instead of beside ``__file__``.
    """
    beside = Path(__file__).resolve().parent / "icons"
    if beside.is_dir():
        return beside
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        bundled = Path(meipass) / "shutterbox" / "icons"
        if bundled.is_dir():
            return bundled
    return beside


_ICON_DIR = _resolve_icon_dir()
_CACHE: dict[str, QIcon] = {}


class PaletteSvgIconEngine(QIconEngine):
    """Render SVG currentColor using text colours, including the disabled state."""

    def __init__(self, svg: bytes, palette: QPalette) -> None:
        super().__init__()
        self._svg = svg
        self._palette = QPalette(palette)

    def clone(self) -> PaletteSvgIconEngine:
        return PaletteSvgIconEngine(self._svg, self._palette)

    def paint(
        self, painter: QPainter, rect: QRect, mode: QIcon.Mode, state: QIcon.State
    ) -> None:
        group = (
            QPalette.ColorGroup.Disabled
            if mode == QIcon.Mode.Disabled
            else QPalette.ColorGroup.Active
        )
        color = self._palette.color(group, QPalette.ColorRole.ButtonText)
        # SVG currentColor does not inherit the palette from QToolButton/QIcon.
        svg = self._svg.replace(b"currentColor", color.name().encode("ascii"))
        renderer = QSvgRenderer(QByteArray(svg))
        renderer.render(painter, QRectF(rect))

    def pixmap(self, size: QSize, mode: QIcon.Mode, state: QIcon.State) -> QPixmap:
        pixmap = QPixmap(size)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        try:
            self.paint(painter, QRect(0, 0, size.width(), size.height()), mode, state)
        finally:
            painter.end()
        return pixmap


def _palette() -> QPalette:
    app = QApplication.instance()
    return app.palette() if app is not None else QPalette()


def icon(name: str) -> QIcon:
    """Return the cached palette-aware QIcon for a vendored glyph name."""
    cached = _CACHE.get(name)
    if cached is not None:
        return cached
    path = _ICON_DIR / f"{name}.svg"
    if not path.exists():
        raise FileNotFoundError(f"unknown icon {name!r}")
    qicon = QIcon(PaletteSvgIconEngine(path.read_bytes(), _palette()))
    _CACHE[name] = qicon
    return qicon


def refresh() -> None:
    """Drop every cached icon so the next icon() re-reads the palette."""
    _CACHE.clear()


def available_icons() -> tuple[str, ...]:
    return tuple(sorted(p.stem for p in _ICON_DIR.glob("*.svg")))
