"""Zoom/pan preview with two-tier loading.

Tier 1 (fast): a draft-decoded proxy (libjpeg scale factor, then LANCZOS to
PROXY_MAX) renders synchronously ~100 ms after a click, so pixels beat the
full decode in the queue. Tier 2: the full decode + LANCZOS proxy lands ~1 s
later and quietly sharpens the view. The full-res *render* is demand-only:
it runs when the view transitions to 1:1, or debounced
while an existing full-res pixmap is warm and the edits change; culling at
fit zoom never pays for it.

Geometry: the scene rect is always the *source* pixel size. The proxy item
is scaled up to source dims (item scale = source/proxy) so scene coordinates
equal source coordinates in both tiers - the picker maps clicks straight to
source pixels and fit/centre math is tier-independent. The full-res item is
unscaled, hence pixel-exact at 1:1.

Zoom rules: manual range 1%-400%, wheel x1.25 per notch at the
cursor, ``1`` = 100%, ``0``/``F`` = fit (fit is exempt from the floor),
double-click toggles fit/1:1, drag-pan. Smooth (bilinear) whenever scale
!= 1, Fast (nearest) at exactly 1:1 with integer-pan snapping. Scrollbar
values are device pixels: scene = (view + scroll) / scale.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
from PIL import Image, ImageOps
from PySide6.QtCore import QObject, QEvent, QPoint, Qt, QThreadPool, QTimer, QRunnable, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QPalette, QPen, QPixmap, QTransform
from PySide6.QtWidgets import (
    QApplication,
    QGraphicsPixmapItem,
    QGraphicsScene,
    QGraphicsView,
    QWidget,
)

from . import histogram
from .pipeline import DEFAULT_EDITS, Edits, linearise, load_jpeg, render

PROXY_MAX = 1600  # keeps the synchronous proxy re-render under ~100 ms
HIST_W, HIST_H = 280, 140
HIST_MARGIN = 8
_HIST_COLORS = ((235, 70, 70), (70, 235, 90), (90, 140, 255))
ZOOM_MIN, ZOOM_MAX = 0.01, 4.0
WHEEL_STEP = 1.25
DEBOUNCE_MS = 250
# Light theme: flat neutral-grey backdrop behind the image; the dark theme
# keeps the palette-driven default.
LIGHT_BG = QColor(146, 146, 146)


def _is_light_theme() -> bool:
    """True when the app currently shows the light color scheme.

    Prefers the explicit scheme hint (Qt 6.5+, incl. the View > Theme
    override); on platforms that do not report it, falls back to palette
    lightness (the same heuristic pyqtgraph/Qt use: light text on a dark
    window = dark).
    """
    app = QApplication.instance()
    if app is None:
        return True
    scheme = app.styleHints().colorScheme()
    if scheme == Qt.ColorScheme.Light:
        return True
    if scheme == Qt.ColorScheme.Dark:
        return False
    pal = app.palette()
    return pal.color(QPalette.ColorRole.WindowText).lightness() <= pal.color(
        QPalette.ColorRole.Window
    ).lightness()


class _Signals(QObject):
    fast = Signal(int, object)  # gen, dict {proxy, size} | None
    loaded = Signal(int, object)  # gen, dict | None
    full = Signal(int, int, object)  # load gen, edits gen, uint8 array | None

    def __init__(self) -> None:
        super().__init__()
        self.cancelled = False  # set at shutdown so jobs skip work and emits


class _FastProxyJob(QRunnable):
    """Draft-decoded proxy for instant first pixels.

    libjpeg scales the decode (typically 1/2 for a 16-24 MP file at this
    target), LANCZOS lands it at PROXY_MAX, and the LUT linearise makes the
    whole tier ~100 ms instead of the seconds a full decode costs. Draft is
    a hint: unsupported scales degrade to a full decode, never to wrong
    pixels.
    """

    def __init__(self, path: Path, gen: int, signals: _Signals) -> None:
        super().__init__()
        self._path = path
        self._gen = gen
        self._signals = signals

    def run(self) -> None:
        if self._signals.cancelled:
            return
        data: dict | None = None
        try:
            with Image.open(self._path) as im:
                # source dims come from the header, before draft(): the scene
                # rect must be tier-independent
                w0, h0 = im.size
                ori = im.getexif().get(274, 1)
                im.draft("RGB", (PROXY_MAX, PROXY_MAX))
                im = ImageOps.exif_transpose(im)
                im = im.convert("RGB")
                if ori in (5, 6, 7, 8):
                    w0, h0 = h0, w0
                scale = min(1.0, PROXY_MAX / max(w0, h0))
                if scale < 1.0:
                    im = im.resize(
                        (max(1, round(w0 * scale)), max(1, round(h0 * scale))),
                        Image.LANCZOS,
                    )
                data = {"proxy": linearise(np.array(im, dtype=np.uint8)), "size": (w0, h0)}
        except Exception:
            data = None
        if data is None:
            return  # the full-res tier reports failures
        try:
            self._signals.fast.emit(self._gen, data)
        except RuntimeError:
            pass  # widget gone at shutdown; worker must not raise


class _DecodeJob(QRunnable):
    """Decode + linearise full res, and build the proxy linear buffer."""

    def __init__(self, path: Path, gen: int, signals: _Signals) -> None:
        super().__init__()
        self._path = path
        self._gen = gen
        self._signals = signals

    def run(self) -> None:
        if self._signals.cancelled:
            return
        data: dict | None = None
        try:
            src = load_jpeg(self._path)
            lin = linearise(src)
            h, w = src.shape[:2]
            scale = min(1.0, PROXY_MAX / max(w, h))
            if scale < 1.0:
                small = Image.fromarray(src).resize(
                    (max(1, round(w * scale)), max(1, round(h * scale))),
                    Image.LANCZOS,
                )
                proxy = linearise(np.array(small, dtype=np.uint8))
            else:
                proxy = lin
            data = {"lin": lin, "proxy": proxy, "size": (w, h)}
        except Exception:
            data = None
        try:
            self._signals.loaded.emit(self._gen, data)
        except RuntimeError:
            pass  # widget gone at shutdown; worker must not raise


class _FullJob(QRunnable):
    """Full-res render of one edits snapshot."""

    def __init__(self, lin: np.ndarray, edits: Edits, gen: int, edits_gen: int,
                 signals: _Signals) -> None:
        super().__init__()
        self._lin = lin
        self._edits = edits
        self._gen = gen
        self._edits_gen = edits_gen
        self._signals = signals

    def run(self) -> None:
        if self._signals.cancelled:
            return
        out: np.ndarray | None = None
        try:
            out = render(self._lin, self._edits)
        except Exception:
            out = None
        try:
            self._signals.full.emit(self._gen, self._edits_gen, out)
        except RuntimeError:
            pass  # widget gone at shutdown; worker must not raise


class _HistOverlay(QWidget):
    """Fixed histogram HUD, composited as a sibling stacked over the viewport.

    Painting the histogram from the view's paintEvent into the viewport baked
    it into the viewport's backing store, where scene scrolling/panning -
    which blits and partially repaints that store - could smear or
    double-expose it. As its own mouse-transparent child widget the overlay is
    never touched by scene repaints; it simply stays stacked on top.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        # drag-pan and the picker must work straight through the overlay
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        # no opaque backdrop: the semi-transparent panel must let the image
        # show through it
        self.setAttribute(Qt.WA_NoSystemBackground)
        self.setFixedSize(HIST_W, HIST_H)
        self._pixmap: QPixmap | None = None

    def set_pixmap(self, pm: QPixmap | None) -> None:
        self._pixmap = pm
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        if self._pixmap is None or self._pixmap.isNull():
            return
        p = QPainter(self)
        p.drawPixmap(0, 0, self._pixmap)
        p.end()


class Preview(QGraphicsView):
    zoom_changed = Signal(float)
    load_finished = Signal(str)
    load_failed = Signal(str)
    picker_clicked = Signal(int, int)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._scene = QGraphicsScene(self)
        self.setScene(self._scene)
        # two tiers: proxy (scaled to source dims) and full-res (unscaled)
        self._item_proxy = QGraphicsPixmapItem()
        self._item_full = QGraphicsPixmapItem()
        self._item_full.setZValue(1)
        self._scene.addItem(self._item_proxy)
        self._scene.addItem(self._item_full)
        self._item_proxy.hide()
        self._item_full.hide()
        self.setTransformationAnchor(QGraphicsView.NoAnchor)
        self.setDragMode(QGraphicsView.NoDrag)
        self.setMouseTracking(True)
        self.setAlignment(Qt.AlignCenter)  # fit centres when image < viewport

        self._signals = _Signals()
        self._signals.fast.connect(self._on_fast)
        self._signals.loaded.connect(self._on_loaded)
        self._signals.full.connect(self._on_full)

        self._gen = 0
        self._edits_gen = 0
        self._path: str | None = None
        self._lin_full: np.ndarray | None = None
        self._lin_proxy: np.ndarray | None = None
        self._compare_pixmap: QPixmap | None = None
        self._comparing = False  # hold-to-compare is showing the default edits
        self._full_pixmap: QPixmap | None = None
        self._full_inflight: tuple[int, int] | None = None
        self._full_decoding = False  # re-decode job in flight after an eviction
        self._full_rendered: tuple[int, int] | None = None
        self._fit_done = False
        self._proxy_scale = 1.0  # proxy px per source px; full-res demand threshold
        self._edits = Edits()
        self._scale = 1.0
        self._picker = False
        self._drag_start: QPoint | None = None
        self._drag_vals: tuple[int, int] | None = None
        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(DEBOUNCE_MS)
        self._debounce.timeout.connect(self._request_full)
        self._hist_enabled = False
        self._hist_frame: np.ndarray | None = None
        self._hist_counts: np.ndarray | None = None
        self._hist_pixmap: QPixmap | None = None
        # Fixed histogram HUD; see _HistOverlay for why it is not painted
        # into the viewport.
        self._hist_overlay = _HistOverlay(self)
        self.viewport().installEventFilter(self)

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        # The viewport is resized whenever the window resizes or a scrollbar
        # appears/disappears on zoom; keep the overlay pinned to its corner.
        if obj is self.viewport() and event.type() == QEvent.Type.Resize:
            self._position_hist_overlay()
        return super().eventFilter(obj, event)

    def _position_hist_overlay(self) -> None:
        ov = self._hist_overlay
        if not (self._hist_enabled and self._hist_pixmap is not None):
            ov.hide()
            return
        vp = self.viewport()
        vpg = vp.geometry()
        x = vpg.left() + vp.width() - HIST_MARGIN - HIST_W
        y = vpg.top() + vp.height() - HIST_MARGIN - HIST_H
        if x < vpg.left() or y < vpg.top():
            ov.hide()  # viewport too small for the overlay
            return
        ov.move(x, y)
        ov.raise_()
        ov.show()

    def drawBackground(self, painter, rect) -> None:  # noqa: N802
        # Light theme gets a flat grey backdrop; dark keeps the palette-driven
        # default. The scheme is re-read per paint so theme switches (menu or
        # live OS change) are picked up without any extra event wiring.
        if _is_light_theme():
            painter.fillRect(rect, LIGHT_BG)
        else:
            super().drawBackground(painter, rect)

    def event(self, e) -> bool:
        # The backdrop is palette/scheme-driven; a palette/style change
        # means it may have flipped, so repaint.
        if e.type() in (
            QEvent.Type.PaletteChange,
            QEvent.Type.ApplicationPaletteChange,
            QEvent.Type.StyleChange,
        ):
            self.viewport().update()
        return super().event(e)

    # -- loading -------------------------------------------------------------
    def load(self, path: str | Path) -> None:
        self._gen += 1
        self._path = str(path)
        self._lin_full = None
        self._lin_proxy = None
        self._compare_pixmap = None
        self._comparing = False
        self._full_pixmap = None
        self._full_inflight = None
        self._full_decoding = False
        self._full_rendered = None
        self._fit_done = False
        self._proxy_scale = 1.0
        self._item_proxy.setPixmap(QPixmap())
        self._item_full.setPixmap(QPixmap())
        self._scene.setSceneRect(0, 0, 1, 1)
        # fast tier first so first pixels beat the full decode in the queue
        QThreadPool.globalInstance().start(
            _FastProxyJob(Path(self._path), self._gen, self._signals)
        )
        self._start_decode()

    def _on_fast(self, gen: int, data: object) -> None:
        if gen != self._gen or data is None or self._lin_proxy is not None:
            return
        assert isinstance(data, dict)
        w, h = data["size"]
        self._lin_proxy = data["proxy"]
        self._proxy_scale = self._lin_proxy.shape[1] / w
        self._scene.setSceneRect(0, 0, w, h)
        self._render_proxy()
        self._finish_load()

    def _on_loaded(self, gen: int, data: object) -> None:
        if gen != self._gen:
            return
        if data is None:
            self._full_decoding = False
            self.load_failed.emit(self._path or "")
            return
        assert isinstance(data, dict)
        redecode = self._full_decoding
        self._full_decoding = False
        self._lin_full = data["lin"]
        w, h = data["size"]
        self._scene.setSceneRect(0, 0, w, h)
        if self._lin_proxy is None:
            # fast tier failed or lost the race: upgrade path is the only one
            self._lin_proxy = data["proxy"]
            self._proxy_scale = self._lin_proxy.shape[1] / w
            self._render_proxy()
            self._finish_load()
        else:
            # quiet sharpening: swap the draft proxy for the full-res one
            self._lin_proxy = data["proxy"]
            self._proxy_scale = self._lin_proxy.shape[1] / w
            self._render_proxy()
        if redecode:
            # this landing completed a demand-triggered re-decode: now that
            # the buffer is back, re-check whether the render is still wanted
            # (the zoom level may have moved while the decode was in flight)
            self._maybe_request_full(debounce=False)

    def _finish_load(self) -> None:
        if not self._fit_done:
            self._fit_done = True
            self.fit_view()
        self.load_finished.emit(self._path or "")

    def _on_full(self, gen: int, edits_gen: int, arr: object) -> None:
        # Only the job that set the marker clears it: a stale completion
        # (same gen, older edits_gen) must not un-mark a newer job still in
        # flight, or the next request starts a duplicate render.
        if self._full_inflight == (gen, edits_gen):
            self._full_inflight = None
        if gen != self._gen:
            return
        if edits_gen != self._edits_gen or arr is None:
            return
        self._full_rendered = (gen, edits_gen)
        if self._hist_enabled:
            self._hist_frame = arr
            self._update_hist()
        pm = _pixmap_from_uint8(arr)
        self._full_pixmap = pm
        self._show_full(pm)

    # -- edits / rendering -----------------------------------------------------
    def set_edits(self, edits: Edits) -> None:
        self._edits = edits
        self._edits_gen += 1
        if self._lin_proxy is not None:
            self._render_proxy()
        # The full-res render is demand-only. While it is warm (user was at
        # 1:1) keep it fresh debounced; otherwise wait for the 1:1 transition.
        self._maybe_request_full(debounce=True)

    # -- histogram overlay -----------------------------------------------------
    def set_histogram(self, enabled: bool) -> None:
        self._hist_enabled = bool(enabled)
        self._update_hist()

    def _update_hist(self) -> None:
        if not self._hist_enabled:
            self._hist_pixmap = None
        else:
            frame = self._hist_frame
            if frame is None and self._lin_proxy is not None:
                frame = render(self._lin_proxy, self._edits)
            if frame is None:
                self._hist_counts = None
                self._hist_pixmap = None
            else:
                self._hist_frame = frame
                self._hist_counts = histogram.rgb_counts(frame)
                # Cache the render as a pixmap: the overlay widget blits it on
                # repaint instead of redrawing every polyline each time.
                pm = QPixmap(HIST_W, HIST_H)
                pm.fill(Qt.transparent)
                p = QPainter(pm)
                p.fillRect(0, 0, HIST_W, HIST_H, QColor(0, 0, 0, 110))
                peak = max(1, int(self._hist_counts.max()))
                for c in range(3):
                    p.setPen(QPen(QColor(*_HIST_COLORS[c]), 1))
                    pts = []
                    for i in range(self._hist_counts.shape[1]):
                        x = 1 + i * (HIST_W - 2) / (self._hist_counts.shape[1] - 1)
                        y = HIST_H - 1 - self._hist_counts[c, i] * (HIST_H - 2) / peak
                        pts.append(QPoint(int(round(x)), int(round(y))))
                    p.drawPolyline(pts)
                p.end()
                self._hist_pixmap = pm
        self._hist_overlay.set_pixmap(self._hist_pixmap)
        self._position_hist_overlay()

    def _maybe_request_full(self, debounce: bool) -> None:
        warm = self._full_pixmap is not None
        # any scale above the proxy's linear scale upscales the proxy and
        # must fall back to the full file
        beyond_proxy = self._scale > self._proxy_scale + 1e-6
        if not (warm or beyond_proxy):
            return
        if debounce:
            self._debounce.start()
        else:
            self._request_full()

    def _render_proxy(self) -> None:
        assert self._lin_proxy is not None
        # while comparing, the proxy item must keep showing the default-edits
        # render: an async redraw (the sharpening-proxy swap) must not clobber
        # the compare view mid-hold
        edits = DEFAULT_EDITS if self._comparing else self._edits
        frame = render(self._lin_proxy, edits)
        pm = _pixmap_from_uint8(frame)
        if not self._comparing:
            self._hist_frame = frame
            self._update_hist()
        if self._comparing:
            self._compare_pixmap = pm
        ph, pw = pm.height(), pm.width()
        rect = self._scene.sceneRect()
        # stretch the proxy to source dims so scene coords == source coords
        self._item_proxy.setPixmap(pm)
        self._item_proxy.setTransform(
            QTransform().scale(rect.width() / pw, rect.height() / ph)
        )
        self._show_proxy()

    def _show_proxy(self) -> None:
        if self._item_proxy.pixmap().isNull():
            return
        self._item_full.hide()
        self._item_proxy.show()

    def _show_full(self, pm: QPixmap) -> None:
        if self._comparing:
            return  # deferred: release restores the full view if still current
        # Geometry is pixmap-independent (scene rect fixed, both items
        # stretched to it), so swapping the pixmap keeps the view centred.
        self._item_proxy.hide()
        self._item_full.setPixmap(pm)
        self._item_full.setScale(1)
        self._item_full.show()

    def _request_full(self) -> None:
        if self._path is None:
            return
        if self._lin_full is None:
            self.redecode_full()  # evicted by a deep zoom-out: bring it back
            return
        if self._full_rendered == (self._gen, self._edits_gen):
            return  # this exact snapshot is already on screen
        key = (self._gen, self._edits_gen)
        if self._full_inflight == key:
            return
        self._full_inflight = key
        QThreadPool.globalInstance().start(
            _FullJob(
                self._lin_full, self._edits, self._gen, self._edits_gen, self._signals
            )
        )

    def _start_decode(self) -> None:
        QThreadPool.globalInstance().start(
            _DecodeJob(Path(self._path), self._gen, self._signals)
        )

    def redecode_full(self) -> None:
        """Re-decode the full-res buffer after a deep zoom-out culled it.

        ``_apply_scale`` culls ``_lin_full`` far below the proxy scale to
        keep memory pressure down; this restarts the same decode ``load()``
        runs and ``_on_loaded`` completes the pending render when it lands.
        No-op when the buffer is warm, nothing is loaded, or the initial
        load is still running (its own decode job will populate it).
        """
        if self._lin_full is not None or self._path is None:
            return
        if self._lin_proxy is None or self._full_decoding:
            return
        self._full_decoding = True
        self._start_decode()

    # -- zoom / pan -------------------------------------------------------------
    def _apply_scale(
        self, scale: float, fixed_view: QPoint | None = None, demand_full: bool = True
    ) -> None:
        if fixed_view is not None:
            scene_pos = self.mapToScene(fixed_view)
            self._scale = scale
            self.resetTransform()
            self.scale(scale, scale)
            # Keep scene_pos at fixed_view: scroll = scene * scale - view
            self.horizontalScrollBar().setValue(
                int(round(scene_pos.x() * self._scale - fixed_view.x()))
            )
            self.verticalScrollBar().setValue(
                int(round(scene_pos.y() * self._scale - fixed_view.y()))
            )
        else:
            self._scale = scale
            self.resetTransform()
            self.scale(scale, scale)
        # bilinear (smooth) whenever scale != 1:1, nearest (fast) at 1:1
        self.setRenderHint(QPainter.SmoothPixmapTransform, abs(scale - 1.0) > 1e-9)
        if abs(scale - 1.0) < 1e-9:  # integer-pan snapping at 1:1
            self.horizontalScrollBar().setValue(int(round(self.horizontalScrollBar().value())))
            self.verticalScrollBar().setValue(int(round(self.verticalScrollBar().value())))
        if demand_full and self._scale > self._proxy_scale + 1e-6:
            self._maybe_request_full(debounce=False)  # past proxy detail: full res now
        elif self._scale < 0.1 * self._proxy_scale:
            # evict full-res buffer when zoomed way out to reduce memory pressure
            self._lin_full = None
            self._full_pixmap = None
            self._full_rendered = None
        self.zoom_changed.emit(scale)

    def fit_view(self) -> None:
        rect = self._scene.sceneRect()
        if rect.width() <= 1 or rect.height() <= 1:
            return  # nothing loaded
        vp = self.viewport()
        if vp.width() <= 0 or vp.height() <= 0:
            return
        scale = min(vp.width() / rect.width(), vp.height() / rect.height())
        # fit is exempt from the zoom floor and from the demand rule: fit
        # zoom never pays for the full-res render
        self._apply_scale(scale, vp.rect().center(), demand_full=False)

    def set_zoom_100(self) -> None:
        self._apply_scale(1.0, self.viewport().rect().center())

    def zoom_by(self, factor: float) -> None:
        target = min(max(self._scale * factor, ZOOM_MIN), ZOOM_MAX)
        self._apply_scale(target, self.viewport().rect().center())

    def wheelEvent(self, event) -> None:  # noqa: N802
        steps = event.angleDelta().y() / 120.0
        if steps == 0:
            event.ignore()
            return
        self._zoom_by_at(WHEEL_STEP**steps, event.position().toPoint())
        event.accept()

    def _zoom_by_at(self, factor: float, view_point: QPoint) -> None:
        """Zoom keeping the scene point under ``view_point`` fixed."""
        target = min(max(self._scale * factor, ZOOM_MIN), ZOOM_MAX)
        self._apply_scale(target, view_point)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton and self._picker:
            pt = self.mapToScene(event.position().toPoint())  # == source coords
            rect = self._scene.sceneRect()
            x = min(max(int(round(pt.x())), 0), int(rect.width()) - 1)
            y = min(max(int(round(pt.y())), 0), int(rect.height()) - 1)
            self.picker_clicked.emit(x, y)
            event.accept()
            return
        if event.button() == Qt.LeftButton:
            self._drag_start = event.position().toPoint()
            self._drag_vals = (
                self.horizontalScrollBar().value(),
                self.verticalScrollBar().value(),
            )
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._drag_start is not None and self._drag_vals is not None:
            dx = event.position().toPoint().x() - self._drag_start.x()
            dy = event.position().toPoint().y() - self._drag_start.y()
            # scrollbar values are device pixels: 1:1 with the cursor delta
            self.horizontalScrollBar().setValue(self._drag_vals[0] - dx)
            self.verticalScrollBar().setValue(self._drag_vals[1] - dy)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        self._drag_start = None
        self._drag_vals = None
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        if abs(self._scale - 1.0) < 1e-9:
            self.fit_view()
        else:
            self.set_zoom_100()
        event.accept()

    def keyPressEvent(self, event) -> None:  # noqa: N802
        key = event.key()
        if key == Qt.Key_1:
            self.set_zoom_100()
            event.accept()
            return
        if key in (Qt.Key_0, Qt.Key_F):
            self.fit_view()
            event.accept()
            return
        super().keyPressEvent(event)

    # -- hold-to-compare --------------------------------------------------------
    def analysis_frame(self) -> np.ndarray | None:
        """sRGB uint8 proxy at default edits, for white-balance analysis."""
        if self._lin_proxy is None:
            return None
        return render(self._lin_proxy, DEFAULT_EDITS)

    def set_compare(self, on: bool) -> bool:
        """Show the cached default-edits proxy while held; restore on release.

        The default render is computed once per loaded image. Returns False
        when no proxy exists yet (image still loading).
        """
        if on:
            if self._lin_proxy is None:
                return False
            if self._compare_pixmap is None:
                self._compare_pixmap = _pixmap_from_uint8(
                    render(self._lin_proxy, DEFAULT_EDITS)
                )
            self._comparing = True
            self._item_proxy.setPixmap(self._compare_pixmap)
            self._show_proxy()
            return True
        if self._compare_pixmap is None:
            return False
        self._compare_pixmap = None
        self._comparing = False
        if self._full_pixmap is not None and self._full_rendered == (
            self._gen,
            self._edits_gen,
        ):
            # a full-res render landed during the hold (or was already warm):
            # restore the sharper view instead of dropping back to the proxy
            self._show_full(self._full_pixmap)
        else:
            self._render_proxy()
        return True

    # -- picker ------------------------------------------------------------------
    def set_picker(self, on: bool) -> None:
        self._picker = on
        self.viewport().setCursor(
            Qt.CrossCursor if on else Qt.ArrowCursor
        )

    def picker_active(self) -> bool:
        return self._picker

    # -- accessors ----------------------------------------------------------------
    def shutdown(self) -> None:
        """Cancel in-flight jobs so nothing emits into a dying app."""
        self._signals.cancelled = True
        self._debounce.stop()

    def clear(self) -> None:
        """Drop everything (used when the last image is deleted)."""
        self._gen += 1
        self._debounce.stop()
        self._lin_full = None
        self._lin_proxy = None
        self._compare_pixmap = None
        self._comparing = False
        self._full_pixmap = None
        self._full_inflight = None
        self._full_decoding = False
        self._full_rendered = None
        self._fit_done = False
        self._item_proxy.setPixmap(QPixmap())
        self._item_full.setPixmap(QPixmap())
        self._item_proxy.hide()
        self._item_full.hide()
        self._scene.setSceneRect(0, 0, 1, 1)
        self._path = None
        # drop the histogram so no stale overlay lingers over the empty view
        self._hist_frame = None
        self._update_hist()

    def scale_factor(self) -> float:
        return self._scale

    def display_pixmap(self) -> QPixmap:
        if self._item_full.isVisible():
            return self._item_full.pixmap()
        return self._item_proxy.pixmap()

    def full_pixmap(self) -> QPixmap | None:
        return self._full_pixmap

    def linear_full(self) -> np.ndarray | None:
        return self._lin_full


def _pixmap_from_uint8(arr: np.ndarray) -> QPixmap:
    arr = np.ascontiguousarray(arr, dtype=np.uint8)
    h, w = arr.shape[:2]
    img = QImage(arr.data, w, h, 3 * w, QImage.Format_RGB888).copy()
    return QPixmap.fromImage(img)
