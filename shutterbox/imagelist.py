"""Flat JPEG list: directory scan, natural sort, lazy thumbnails, marker.

The list is non-recursive, case-insensitive on ``.jpg``/``.jpeg``, skips
hidden files, and sorts naturally (DSC_9779 < DSC_9780 < DSC_10000).
Thumbnails load asynchronously on the global QThreadPool with an LRU cache;
the list is usable (names only) before thumbnails arrive. Items whose sidecar
differs from default edits get a small corner dot.
"""

from __future__ import annotations

from collections import OrderedDict
from pathlib import Path

import numpy as np
from PIL import Image, ImageOps
from PySide6.QtCore import QObject, QRunnable, QSize, QSettings, Qt, QThreadPool, Signal
from PySide6.QtGui import QColor, QIcon, QImage, QPainter, QPixmap
from PySide6.QtWidgets import QListWidget, QListWidgetItem, QListView

from . import exporter
from .sidecar import load as load_sidecar
from .sorting import natural_key

THUMB_PX = 128
_LRU_CAP = 96
_MARKER_COLOR = QColor(255, 140, 0)
_JPEG_SUFFIXES = {".jpg", ".jpeg"}
SORT_BY_FILENAME_KEY = "ui/sort_by_filename"


def sort_by_filename_enabled() -> bool:
    """Read the sort toggle from QSettings, tolerating ini string values.

    Qt's ini reader hands back ``"false"``/``"true"`` as *strings*, and
    ``bool("false")`` is True, so the raw value must be parsed here rather
    than coerced; a real bool (fresh write in the same session) is also
    accepted.
    """
    value = QSettings().value(SORT_BY_FILENAME_KEY, False)
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes", "on")
    return bool(value)


class _Signals(QObject):
    thumb = Signal(str, object)  # path, QImage | None
    status = Signal(str)


class _ThumbJob(QRunnable):
    """Decode one JPEG to a thumbnail QImage (draft mode for speed)."""

    def __init__(self, path: Path, signals: _Signals) -> None:
        super().__init__()
        self._path = path
        self._signals = signals

    def run(self) -> None:
        img: QImage | None = None
        try:
            with Image.open(self._path) as im:
                im.draft("RGB", (THUMB_PX * 2, THUMB_PX * 2))
                im = ImageOps.exif_transpose(im)
                im.thumbnail((THUMB_PX, THUMB_PX))
                arr = np.array(im.convert("RGB"), dtype=np.uint8)
                h, w = arr.shape[:2]
                img = QImage(arr.data, w, h, 3 * w, QImage.Format_RGB888).copy()
        except Exception:
            img = None
        self._signals.thumb.emit(str(self._path), img)


class ImageList(QListWidget):
    thumb_ready = Signal(str)  # a thumbnail arrived or failed
    status = Signal(str)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        # ListMode (icon left, filename right): the IconMode delegate proved
        # unreliable at computing cell sizes for mixed thumb aspect ratios
        # (text clipped out of the cell). Rows are robust here.
        self.setViewMode(QListView.ListMode)
        self.setResizeMode(QListView.Adjust)
        self.setIconSize(QSize(THUMB_PX, THUMB_PX))
        self.setSelectionMode(QListWidget.ExtendedSelection)
        self.setUniformItemSizes(False)
        self._signals = _Signals()
        self._signals.thumb.connect(self._on_thumb)
        self._cache: OrderedDict[str, QImage] = OrderedDict()
        self._edited: set[str] = set()
        self._dir: Path | None = None

    # -- scanning -----------------------------------------------------------
    def open_directory(self, directory: str | Path) -> int:
        """Replace the list contents; returns the number of JPEGs found."""
        self.clear()
        self._cache.clear()
        self._edited.clear()
        self._dir = Path(directory)
        paths = [
            p
            for p in self._dir.iterdir()
            if p.is_file()
            and p.suffix.lower() in _JPEG_SUFFIXES
            and not p.name.startswith(".")
        ]
        paths.sort(key=self._sort_key(paths))
        for p in paths:
            item = QListWidgetItem(p.name)
            item.setData(Qt.UserRole, str(p))
            item.setToolTip(str(p))
            self.addItem(item)
            edits, _warn = load_sidecar(p)
            if not edits.is_default():
                self._edited.add(str(p))
            self._start_thumb(p)
        return len(paths)

    def _sort_key(self, paths: list[Path]):
        """Sort function for the scan (plan decision 23).

        Default order is capture time: DateTimeOriginal ascending, files
        without the tag grouped last in natural filename order, equal
        timestamps tie-break on natural filename. Times come from ONE
        batched exiftool call (never one subprocess per file); with the
        filename toggle on, or exiftool unavailable, the order is Rev 4's
        natural sort and the fallback is reported on the status signal.
        """
        if sort_by_filename_enabled():
            return lambda p: natural_key(p.name)
        if not exporter.exiftool_available():
            self.status.emit("exiftool unavailable; sorted by filename")
            return lambda p: natural_key(p.name)
        try:
            times = exporter.capture_times_batch(paths)
        except Exception:
            self.status.emit("capture times unavailable; sorted by filename")
            return lambda p: natural_key(p.name)
        index = {p: i for i, p in enumerate(paths)}

        def key(p: Path):
            t = times[index[p]]
            if t is None:
                return (1, 0.0, natural_key(p.name))
            return (0, t, natural_key(p.name))

        return key

    def wait_for_thumbs(self, ms: int = 10000) -> bool:
        return QThreadPool.globalInstance().waitForDone(ms)

    def _start_thumb(self, path: Path) -> None:
        QThreadPool.globalInstance().start(_ThumbJob(path, self._signals))

    def invalidate_thumb(self, path_str: str) -> None:
        """Drop the cached thumbnail and re-decode it (after a rotation)."""
        self._cache.pop(path_str, None)
        item = self._item_for(path_str)
        if item is None:
            return
        item.setIcon(QIcon())
        if Path(path_str).exists():
            self._start_thumb(Path(path_str))

    # -- items ----------------------------------------------------------------
    def _item_for(self, path_str: str) -> QListWidgetItem | None:
        for i in range(self.count()):
            item = self.item(i)
            if item.data(Qt.UserRole) == path_str:
                return item
        return None

    def _on_thumb(self, path_str: str, img: object) -> None:
        item = self._item_for(path_str)
        if item is None:  # removed meanwhile
            return
        if img is None:
            self.status.emit(f"skipped unreadable JPEG: {Path(path_str).name}")
            self.takeItem(self.row(item))
            return
        qimg = img  # QImage
        self._cache[path_str] = qimg
        while len(self._cache) > _LRU_CAP:
            self._cache.popitem(last=False)
        self._paint_item(item, qimg)

    def _paint_item(self, item: QListWidgetItem, qimg: QImage) -> None:
        pm = QPixmap.fromImage(qimg)
        if item.data(Qt.UserRole) in self._edited:
            painter = QPainter(pm)
            d = 12
            painter.setPen(Qt.NoPen)
            painter.setBrush(_MARKER_COLOR)
            painter.drawEllipse(pm.width() - d - 2, pm.height() - d - 2, d, d)
            painter.end()
        item.setIcon(QIcon(pm))

    def refresh_marker(self, path_str: str) -> None:
        """Re-compose the item icon after the sidecar state changed."""
        item = self._item_for(path_str)
        if item is None:
            return
        if self._is_edited(path_str):
            self._edited.add(path_str)
        else:
            self._edited.discard(path_str)
        qimg = self._cache.get(path_str)
        if qimg is None:
            return  # marker will be composed when the thumb arrives
        self._paint_item(item, qimg)

    def _is_edited(self, path_str: str) -> bool:
        edits, _ = load_sidecar(path_str)
        return not edits.is_default()

    # -- queries ----------------------------------------------------------------
    def selected_paths(self) -> list[str]:
        return [i.data(Qt.UserRole) for i in self.selectedItems()]

    def current_path(self) -> str | None:
        item = self.currentItem()
        if item is None and self.count():
            item = self.item(0)
        return item.data(Qt.UserRole) if item is not None else None

    def path_of(self, row: int) -> str | None:
        item = self.item(row)
        return item.data(Qt.UserRole) if item is not None else None

    def row_of(self, path_str: str | None) -> int | None:
        """Row index of ``path_str``, or None when absent."""
        if path_str is None:
            return None
        item = self._item_for(path_str)
        return self.row(item) if item is not None else None

    def remove_paths(self, paths: list[str]) -> None:
        """Remove the items for ``paths`` (used after trashing files)."""
        for p in paths:
            item = self._item_for(p)
            if item is not None:
                self.takeItem(self.row(item))

    def select_row(self, row: int) -> None:
        if 0 <= row < self.count():
            # single selection: a caller naming one row means *only* that row
            self.clearSelection()
            self.setCurrentItem(self.item(row))
            self.item(row).setSelected(True)
