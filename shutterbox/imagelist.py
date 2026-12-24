"""Flat JPEG list: directory scan, natural sort, lazy thumbnails, marker.

The list is non-recursive, case-insensitive on ``.jpg``/``.jpeg``, skips
hidden files, and sorts naturally (DSC_9779 < DSC_9780 < DSC_10000).

Thumbnails are viewport-driven (Rev 6 decision 4): a dedicated 4-thread pool
decodes only the rows visible plus a margin, capped at THUMB_PUMP_CAP jobs in
flight, refilled debounced on scroll/resize and topped up on a timer. The
capture-time order (decision 24) is fetched on a worker; the list shows
filename order first and reshuffles once the keys land, preserving the
current image and selection by path. Items whose sidecar differs from default
edits get a small corner dot, and every loaded thumbnail carries a star
badge top-right: filled gold when the photo is a favorite, a translucent
white outline when not. Clicking a badge toggles that photo's favorite
without moving the selection; ``favorite_clicked`` carries the path. The
session-only favorites filter hides every non-favorite row (hidden rows
collapse in list mode) and ``all_paths`` then reports the visible rows.
"""

from __future__ import annotations

from collections import OrderedDict
import io
import math
from pathlib import Path

import numpy as np
import piexif
from PIL import Image, ImageOps
from PySide6.QtCore import (
    QEvent,
    QObject,
    QPoint,
    QPointF,
    QRect,
    QRunnable,
    QSize,
    QSettings,
    Qt,
    QThreadPool,
    QTimer,
    Signal,
)
from PySide6.QtGui import QColor, QIcon, QImage, QPainter, QPixmap, QPen
from PySide6.QtWidgets import (
    QListWidget,
    QListWidgetItem,
    QListView,
    QStyle,
    QStyleOptionViewItem,
    QStyledItemDelegate,
)

from . import exporter
from .sidecar import load as load_sidecar
from .sidecar import load_full
from .sorting import natural_key

THUMB_PX = 128
_LRU_CAP = 96
_THUMB_THREADS = 4  # Rev 6 decision 4: background thumbnail pool size
_THUMB_PUMP_CAP = 24  # in-flight + queued jobs the viewport pump keeps
_MARGIN_SCREENS = 2  # rows of margin beyond the visible span
REFILL_DEBOUNCE_MS = 150
TOPUP_MS = 250
_MARKER_COLOR = QColor(255, 140, 0)
_STAR_FILLED = QColor(0xFF, 0xC2, 0x4B)
_STAR_HAIRLINE = QColor(0, 0, 0, 160)
_STAR_OUTLINE = QColor(255, 255, 255, 190)
_BADGE_PX = 16
_BADGE_INSET = 2
_JPEG_SUFFIXES = {".jpg", ".jpeg"}
SORT_BY_FILENAME_KEY = "ui/sort_by_filename"


def _draw_star_badge(painter: QPainter, width: int, height: int, favorite: bool) -> None:
    """Star badge in the top-right of a thumbnail (plan D15).

    Filled gold with a dark hairline when favorite; a translucent white
    outline when not. The box is fixed-pixel so the hit region stays the
    same size at any thumbnail size (assumption A4).
    """
    cx = width - _BADGE_INSET - _BADGE_PX / 2
    cy = _BADGE_INSET + _BADGE_PX / 2
    r_out = _BADGE_PX / 2 - 1
    r_in = r_out * 0.42
    pts = []
    for i in range(10):
        r = r_out if i % 2 == 0 else r_in
        angle = math.radians(-90 + i * 36)
        pts.append(QPointF(cx + r * math.cos(angle), cy + r * math.sin(angle)))
    if favorite:
        painter.setBrush(_STAR_FILLED)
        painter.setPen(QPen(_STAR_HAIRLINE, 1))
    else:
        painter.setBrush(Qt.NoBrush)
        painter.setPen(QPen(_STAR_OUTLINE, 1))
    painter.drawPolygon(pts)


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
    thumb = Signal(str, object, int)  # path, QImage | None, decode epoch
    keys = Signal(int, object)  # fetch gen, dict path->time | None
    status = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self.cancelled = False  # set at shutdown so jobs skip work and emits


_ORIENT_OPS = {
    2: Image.FLIP_LEFT_RIGHT,
    3: Image.ROTATE_180,
    4: Image.FLIP_TOP_BOTTOM,
    5: Image.TRANSPOSE,
    6: Image.ROTATE_270,
    7: Image.TRANSVERSE,
    8: Image.ROTATE_90,
}


def _qimage_from_rgb(arr: np.ndarray) -> QImage:
    h, w = arr.shape[:2]
    return QImage(arr.data, w, h, 3 * w, QImage.Format_RGB888).copy()


def embedded_thumbnail(path: Path) -> QImage | None:
    """The JPEG's embedded EXIF thumbnail, when it is big enough to trust.

    Some cameras write a small JPEG into the EXIF thumbnail IFD; decoding
    that skips the full-image decode. Only used when its long side is at
    least THUMB_PX so it is never upscaled, and the Orientation tag is
    applied so the result matches the draft-mode decode of the same file.
    Returns None for anything missing, odd or corrupt so the caller falls
    back to the full decode.
    """
    try:
        exif = piexif.load(str(path))
        blob = exif.get("thumbnail")
        if not blob:
            return None
        with Image.open(io.BytesIO(blob)) as im:
            im.load()
            if max(im.size) < THUMB_PX:
                return None
            orient = int(exif.get("0th", {}).get(piexif.ImageIFD.Orientation, 1))
            op = _ORIENT_OPS.get(orient)
            if op is not None:
                im = im.transpose(op)
            im.thumbnail((THUMB_PX, THUMB_PX))
            arr = np.array(im.convert("RGB"), dtype=np.uint8)
        return _qimage_from_rgb(arr)
    except Exception:
        return None


class _ThumbJob(QRunnable):
    """Decode one JPEG to a thumbnail QImage (embedded thumb, else draft)."""

    def __init__(self, path: Path, epoch: int, signals: _Signals) -> None:
        super().__init__()
        self._path = path
        self._epoch = epoch
        self._signals = signals

    def run(self) -> None:
        if self._signals.cancelled:
            return
        img = embedded_thumbnail(self._path)
        if img is None:
            try:
                with Image.open(self._path) as im:
                    im.draft("RGB", (THUMB_PX * 2, THUMB_PX * 2))
                    im = ImageOps.exif_transpose(im)
                    im.thumbnail((THUMB_PX, THUMB_PX))
                    img = _qimage_from_rgb(np.array(im.convert("RGB"), dtype=np.uint8))
            except Exception:
                img = None
        try:
            self._signals.thumb.emit(str(self._path), img, self._epoch)
        except RuntimeError:
            pass  # widget gone at shutdown; worker must not raise


class _KeyJob(QRunnable):
    """Batched exiftool capture-time fetch off the UI thread (Rev 6)."""

    def __init__(self, paths: list[Path], gen: int, signals: _Signals) -> None:
        super().__init__()
        self._paths = paths
        self._gen = gen
        self._signals = signals

    def run(self) -> None:
        if self._signals.cancelled:
            return
        data: object = None
        try:
            times = exporter.capture_times_batch(self._paths)
            data = {str(p): t for p, t in zip(self._paths, times)}
        except Exception:
            data = None
        try:
            self._signals.keys.emit(self._gen, data)
        except RuntimeError:
            pass  # widget gone at shutdown; worker must not raise


class ImageList(QListWidget):
    thumb_ready = Signal(str)  # a thumbnail arrived or failed
    status = Signal(str)
    favorite_clicked = Signal(str)  # a thumbnail's star badge was clicked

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
        self._signals.keys.connect(self._on_keys)
        self._cache: OrderedDict[str, QImage] = OrderedDict()
        self._edited: set[str] = set()
        self._favorite: set[str] = set()
        self._filter_on = False
        self._dir: Path | None = None
        self._by_path: dict[str, QListWidgetItem] = {}
        self._pending: set[str] = set()  # queued or running thumb jobs
        self._thumb_epoch: dict[str, int] = {}  # bumps drop stale in-flight decodes
        self._cap_keys: dict[str, float | None] = {}
        self._key_gen = 0
        # dedicated pool: never shares threads with decode/full-res jobs
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(_THUMB_THREADS)
        self._refill_timer = QTimer(self)
        self._refill_timer.setSingleShot(True)
        self._refill_timer.setInterval(REFILL_DEBOUNCE_MS)
        self._refill_timer.timeout.connect(self._refill_thumbs)
        self._topup_timer = QTimer(self)
        self._topup_timer.setInterval(TOPUP_MS)
        self._topup_timer.timeout.connect(self._topup)
        self._topup_timer.start()
        self.viewport().installEventFilter(self)

    # -- scanning -----------------------------------------------------------
    def open_directory(self, directory: str | Path) -> int:
        """Replace the list contents; returns the number of JPEGs found."""
        self.clear()
        self._cache.clear()
        self._edited.clear()
        self._favorite.clear()
        self._cap_keys.clear()  # keys are per-directory; never carry over
        self._thumb_epoch.clear()
        self._dir = Path(directory)
        paths = [
            p
            for p in self._dir.iterdir()
            if p.is_file()
            and p.suffix.lower() in _JPEG_SUFFIXES
            and not p.name.startswith(".")
        ]
        # filename order first: the capture-time keys are a worker round
        # trip (Rev 6 decision 1), never a blocker for the window
        paths.sort(key=lambda p: natural_key(p.name))
        for p in paths:
            item = QListWidgetItem(p.name)
            item.setData(Qt.UserRole, str(p))
            item.setToolTip(str(p))
            self._by_path[str(p)] = item
            self.addItem(item)
            edits, fav, _warn = load_full(p)
            if not edits.is_default():
                self._edited.add(str(p))
            if fav:
                self._favorite.add(str(p))
        self._start_key_fetch()
        self._refill_thumbs()
        return len(paths)

    def _start_key_fetch(self) -> None:
        """Fetch capture-time keys on a worker; filename order stays until
        the batch lands, then the list reshuffles in place."""
        self._key_gen += 1
        gen = self._key_gen
        if sort_by_filename_enabled():
            return
        if not exporter.exiftool_available():
            self.status.emit("exiftool unavailable; sorted by filename")
            return
        self.status.emit("reading capture times…")
        paths = [Path(self.path_of(r)) for r in range(self.count())]
        QThreadPool.globalInstance().start(_KeyJob(paths, gen, self._signals))

    def _on_keys(self, gen: int, data: object) -> None:
        if gen != self._key_gen:
            return
        if data is None:
            self.status.emit("capture times unavailable; sorted by filename")
            return
        assert isinstance(data, dict)
        self._cap_keys = data
        if not sort_by_filename_enabled():
            self._apply_capture_order()

    def _capture_key(self, path_str: str):
        t = self._cap_keys.get(path_str)
        if t is None:
            return (1, 0.0, natural_key(Path(path_str).name))
        return (0, t, natural_key(Path(path_str).name))

    def _apply_capture_order(self) -> None:
        if not self._cap_keys:
            return
        self._reorder(self._capture_key)

    def reapply_sort(self) -> None:
        """Re-sort in memory after the filename toggle changed (no rescan)."""
        if sort_by_filename_enabled():
            self._reorder(lambda p: natural_key(Path(p).name))
            return
        if self._cap_keys:
            self._apply_capture_order()
        else:
            self._start_key_fetch()

    def _reorder(self, keyfunc) -> None:
        """Reorder rows by keyfunc(path) keeping current image + selection."""
        items = [self.item(i) for i in range(self.count())]
        if not items:
            return
        items.sort(key=lambda it: keyfunc(it.data(Qt.UserRole)))
        paths = [it.data(Qt.UserRole) for it in items]
        current = [it.data(Qt.UserRole) for it in self.selectedItems()]
        cur = self.currentItem()
        cur_path = cur.data(Qt.UserRole) if cur is not None else None
        while self.count():
            self.takeItem(0)
        for p in paths:
            self.addItem(self._by_path[p])
        # current first: setCurrentItem syncs the selection model and can drop
        # rows selected before it, so the selection restore comes last
        if cur_path is not None:
            self.setCurrentItem(self._by_path[cur_path])
        for p in current:
            self._by_path[p].setSelected(True)

    # -- thumbnail pump (Rev 6 decision 4) ------------------------------------
    def wait_for_thumbs(self, ms: int = 10000) -> bool:
        """Block until the thumbnail pool is idle (tests, shutdown gates)."""
        return self._pool.waitForDone(ms)

    def _schedule_refill(self) -> None:
        self._refill_timer.start()

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        if obj is self.viewport() and event.type() in (
            QEvent.Type.Scroll,
            QEvent.Type.ScrollPrepare,
            QEvent.Type.Resize,
        ):
            self._schedule_refill()
        return super().eventFilter(obj, event)

    def _visible_span(self) -> tuple[int, int] | None:
        vp = self.viewport()
        if vp.height() <= 0 or self.count() == 0:
            return None
        top = self.itemAt(QPoint(2, vp.rect().top()))
        bottom = self.itemAt(QPoint(2, min(vp.rect().bottom(), vp.height() - 1)))
        first = self.row(top) if top is not None else 0
        last = self.row(bottom) if bottom is not None else self.count() - 1
        return first, min(last, self.count() - 1)

    def _refill_thumbs(self) -> None:
        span = self._visible_span()
        if span is None:
            # hidden or unsized viewport (offscreen tests, collapsed window):
            # pump the head of the list so nothing starves
            lo, hi = 0, min(self.count() - 1, _THUMB_PUMP_CAP - 1)
        else:
            first, last = span
            margin = _MARGIN_SCREENS * (last - first + 1)
            lo = max(0, first - margin)
            hi = min(self.count() - 1, last + margin)
        for row in range(lo, hi + 1):
            if len(self._pending) >= _THUMB_PUMP_CAP:
                return
            item = self.item(row)
            if item is None or item.isHidden():
                continue
            path_str = item.data(Qt.UserRole)
            if path_str in self._cache or path_str in self._pending:
                continue
            self._pending.add(path_str)
            self._pool.start(
                _ThumbJob(
                    Path(path_str), self._thumb_epoch.get(path_str, 0), self._signals
                )
            )

    def _topup(self) -> None:
        if len(self._pending) < _THUMB_PUMP_CAP:
            self._refill_thumbs()

    def _queue_thumb(self, path_str: str) -> None:
        """Queue one thumb outside the viewport pump (rotation, marker miss)."""
        if path_str in self._cache or path_str in self._pending:
            return
        self._pending.add(path_str)
        self._pool.start(
            _ThumbJob(Path(path_str), self._thumb_epoch.get(path_str, 0), self._signals)
        )

    def invalidate_thumb(self, path_str: str) -> None:
        """Drop the cached thumbnail and the in-flight decode of the old
        bytes (epoch bump); the pump re-decodes it on its next top-up."""
        self._thumb_epoch[path_str] = self._thumb_epoch.get(path_str, 0) + 1
        self._cache.pop(path_str, None)
        item = self._item_for(path_str)
        if item is None:
            return
        item.setIcon(QIcon())

    # -- items ----------------------------------------------------------------
    def _item_for(self, path_str: str) -> QListWidgetItem | None:
        return self._by_path.get(path_str)

    def _on_thumb(self, path_str: str, img: object, epoch: int) -> None:
        self._pending.discard(path_str)
        if self._thumb_epoch.get(path_str, 0) != epoch:
            return  # stale decode of pre-rotation bytes: drop on the floor
        # keep the pool saturated: a freed slot refills immediately instead
        # of waiting for the next top-up tick
        if len(self._pending) < _THUMB_PUMP_CAP:
            self._refill_thumbs()
        item = self._item_for(path_str)
        if item is None:  # removed meanwhile
            return
        if img is None:
            self.status.emit(f"skipped unreadable JPEG: {Path(path_str).name}")
            self.takeItem(self.row(item))
            self._by_path.pop(path_str, None)
            return
        qimg = img  # QImage
        self._cache[path_str] = qimg
        while len(self._cache) > _LRU_CAP:
            self._cache.popitem(last=False)
        self._paint_item(item, qimg)

    def _paint_item(self, item: QListWidgetItem, qimg: QImage) -> None:
        pm = QPixmap.fromImage(qimg)
        path_str = item.data(Qt.UserRole)
        edited = path_str in self._edited
        favorite = path_str in self._favorite
        painter = QPainter(pm)
        painter.setRenderHint(QPainter.Antialiasing, True)
        if edited:
            d = 12
            painter.setPen(Qt.NoPen)
            painter.setBrush(_MARKER_COLOR)
            painter.drawEllipse(pm.width() - d - 2, pm.height() - d - 2, d, d)
        _draw_star_badge(painter, pm.width(), pm.height(), favorite)
        painter.end()
        item.setIcon(QIcon(pm))

    def refresh_marker(self, path_str: str) -> None:
        """Re-compose the item icon after the sidecar state changed."""
        item = self._item_for(path_str)
        if item is None:
            return
        edits, fav, _warn = load_full(path_str)
        if not edits.is_default():
            self._edited.add(path_str)
        else:
            self._edited.discard(path_str)
        if fav:
            self._favorite.add(path_str)
        else:
            self._favorite.discard(path_str)
        qimg = self._cache.get(path_str)
        if qimg is None:
            # LRU-evicted: re-queue so the marker is composed on arrival
            # (Rev 6: previously nothing ever re-queued evicted thumbs)
            self._queue_thumb(path_str)
            return
        self._paint_item(item, qimg)

    def is_favorite(self, path_str: str) -> bool:
        """Whether the photo carries the star, per the list's in-memory set.

        The set is the window's single favorite source: open_directory loads
        it from the sidecars, refresh_marker resyncs a path after its sidecar
        changed, and the toggles write through to disk immediately.
        """
        return path_str in self._favorite

    def mousePressEvent(self, event) -> None:  # noqa: N802
        path_str = self._badge_hit(event.position())
        if path_str is not None:
            self.favorite_clicked.emit(path_str)
            event.accept()
            return
        super().mousePressEvent(event)

    def _icon_rect(self, item):
        """Rect the style paints ``item``'s thumbnail into (viewport coords).

        Rebuilds the paint path's style option — the view's own item-view
        option, then the delegate's per-index decoration size — and asks the
        style for its SE_ItemViewItemDecoration layout. The result follows
        the icon wherever the style places it; margins and row padding are
        style-specific, so nothing about the position is assumed here. None
        while the item has no thumbnail: nothing is painted, nothing to hit.
        """
        opt = QStyleOptionViewItem()
        self.initViewItemOption(opt)
        delegate = self.itemDelegate()
        if isinstance(delegate, QStyledItemDelegate):
            delegate.initStyleOption(opt, self.indexFromItem(item))
        opt.rect = self.visualItemRect(item)
        rect = self.style().subElementRect(QStyle.SE_ItemViewItemDecoration, opt, self)
        if not rect.isValid() or rect.width() <= 0 or rect.height() <= 0:
            return None
        return rect

    def _badge_hit(self, pos) -> str | None:
        """Path of the item whose star badge contains ``pos``, or None (plan D2/D4)."""
        point = QPoint(int(pos.x()), int(pos.y()))
        item = self.itemAt(point)
        if item is None:
            return None
        icon = self._icon_rect(item)
        if icon is None:
            return None
        badge = QRect(
            icon.right() + 1 - _BADGE_INSET - _BADGE_PX,
            icon.top() + _BADGE_INSET,
            _BADGE_PX,
            _BADGE_PX,
        )
        if badge.contains(point):
            return item.data(Qt.UserRole)
        return None

    # -- queries ----------------------------------------------------------------
    def all_paths(self) -> list[str]:
        """Visible rows in list order; favorites when the filter is on (D6)."""
        return self.visible_paths()

    def visible_paths(self) -> list[str]:
        """Paths of the rows the view shows; empty when filtered to nothing."""
        return [
            self.item(i).data(Qt.UserRole)
            for i in range(self.count())
            if not self.item(i).isHidden()
        ]

    @property
    def filter_on(self) -> bool:
        return self._filter_on

    def set_favorite_filter(self, on: bool) -> None:
        """Hide every non-favorite row (plan D5); hidden rows collapse."""
        on = bool(on)
        self._filter_on = on
        for path_str, item in self._by_path.items():
            item.setHidden(on and path_str not in self._favorite)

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
        item = self._item_for(path_str)
        return self.row(item) if item is not None else None

    def remove_paths(self, paths: list[str]) -> None:
        """Remove the items for ``paths`` (used after trashing files)."""
        for p in paths:
            item = self._item_for(p)
            if item is not None:
                self.takeItem(self.row(item))
            self._by_path.pop(p, None)
            self._pending.discard(p)

    def select_row(self, row: int) -> None:
        if 0 <= row < self.count():
            # single selection: a caller naming one row means *only* that row
            self.clearSelection()
            self.setCurrentItem(self.item(row))
            self.item(row).setSelected(True)

    def clear(self) -> None:
        """QListWidget.clear plus the path index bookkeeping."""
        super().clear()
        self._by_path.clear()
        self._pending.clear()
        self._thumb_epoch.clear()

    # -- shutdown -----------------------------------------------------------------
    def shutdown(self) -> None:
        """Cancel in-flight jobs so nothing emits into a dying app (Rev 6)."""
        self._signals.cancelled = True
        self._refill_timer.stop()
        self._topup_timer.stop()

    def drain(self, ms: int) -> bool:
        """Bounded wait for the thumbnail pool to go idle after shutdown."""
        return self._pool.waitForDone(ms)
