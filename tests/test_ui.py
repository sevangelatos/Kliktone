"""Stage 2 UI tests (offscreen Qt).

Covers the plan's Stage-2 checks: icons non-null + attribution present,
transformation mode rules (Smooth != 1:1, Fast at 1:1), pixel-exactness at
1:1 with integer pan, fit centring, zoom clamps, and the failure cases
(empty directory, corrupt JPEG skipped with a status message).
"""

from __future__ import annotations

import json
import shutil
import tempfile
import time
from pathlib import Path

import numpy as np
import pytest
from PIL import Image
from PySide6.QtCore import QPoint, QPointF, Qt, QRect, QSettings, QSize, QEvent
from PySide6.QtGui import QColor, QImage, QIcon, QPainter, QPalette, QKeyEvent
from PySide6.QtWidgets import QApplication, QMenu, QMessageBox

from shutterbox.icons import available_icons, icon, refresh as icons_refresh
from shutterbox.imagelist import SORT_BY_FILENAME_KEY, sort_by_filename_enabled, ImageList
from shutterbox.mainwindow import MainWindow
from shutterbox.pipeline import (
    CONTRAST_STEP,
    DEFAULT_EDITS,
    Edits,
    K_DEFAULT,
    PROTECT_KNEE,
    SHADOWS_STEP,
    linearise,
    load_jpeg,
    render,
    render_linear,
)
from shutterbox.preview import ZOOM_MAX, ZOOM_MIN, Preview
from shutterbox.sidecar import load as load_sidecar
from shutterbox.sidecar import sidecar_path
from shutterbox.sidecar import save as save_sidecar


def _wait(cond, timeout_s: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if cond():
            return True
        time.sleep(0.01)
    return cond()


_GRAD_CACHE: dict[tuple[int, int], Path] = {}
_GRAD_DIR: Path | None = None


def _gradient_jpeg(path, w: int = 200, h: int = 100):
    """Encode each shape once per session, copy per test."""
    global _GRAD_DIR
    key = (w, h)
    src = _GRAD_CACHE.get(key)
    if src is None:
        if _GRAD_DIR is None:
            _GRAD_DIR = Path(tempfile.mkdtemp(prefix="shutterbox-grad-"))
        src = _GRAD_DIR / f"grad_{w}x{h}.jpg"
        x = np.linspace(0, 255, w, dtype=np.uint8)
        row = np.tile(x, (h, 1))
        arr = np.stack([row, (row // 2).astype(np.uint8), np.full((h, w), 128, np.uint8)], -1)
        Image.fromarray(arr).save(src, quality=95)
        _GRAD_CACHE[key] = src
    shutil.copy(src, path)
    return path


# -- icons ---------------------------------------------------------------------
def test_icons_non_null(qapp):
    names = available_icons()
    assert len(names) >= 16
    for name in names:
        ic = icon(name)
        assert not ic.isNull(), name
        pm = ic.pixmap(24, 24)
        assert not pm.isNull() and pm.width() == 24
    p = Path(__file__).resolve().parents[1] / "shutterbox" / "icons" / "ATTRIBUTION"
    text = p.read_text()
    assert "Tabler" in text and "MIT" in text and "tabler.io/icons" in text
    assert "mask_editor" in text
    assert "fit-to-screen" in text and "aspect-ratio" in text


# -- list failure cases ----------------------------------------------------------
def test_empty_directory(qapp, tmp_path):
    lst = ImageList()
    n = lst.open_directory(tmp_path)
    assert n == 0
    assert lst.count() == 0
    assert lst.current_path() is None


def test_corrupt_jpeg_skipped_with_status(qapp, tmp_path):
    _gradient_jpeg(tmp_path / "good.jpg")
    (tmp_path / "broken.jpg").write_bytes(b"\xff\xd8\xff\xe0garbage-not-a-jpeg")
    (tmp_path / "notes.txt").write_text("ignored")
    lst = ImageList()
    messages: list[str] = []
    lst.status.connect(messages.append)
    assert lst.open_directory(tmp_path) == 2  # scan counts both JPEGs
    assert lst.wait_for_thumbs()
    assert _wait(lambda: lst.count() == 1)
    assert lst.count() == 1
    assert any("broken.jpg" in m for m in messages)


# -- preview ---------------------------------------------------------------------
def _loaded_preview(qapp, tmp_path, w=200, h=100):
    src = _gradient_jpeg(tmp_path / "img.jpg", w, h)
    prev = Preview()
    prev.resize(800, 600)
    prev.show()
    done = []
    prev.load_finished.connect(done.append)
    prev.load(str(src))
    assert _wait(lambda: bool(done)), "load_finished not emitted"
    return prev, src


def test_fit_centred_and_zoom_clamps(qapp, tmp_path):
    win = _window3(qapp, tmp_path)
    prev = win._preview
    vp = prev.viewport()
    img = prev.display_pixmap()
    # fit scale = min(vp.w/pw, vp.h/ph); fit is exempt from the 25% floor
    fit = min(vp.width() / img.width(), vp.height() / img.height())
    assert prev.scale_factor() == pytest.approx(fit, rel=1e-6)
    centre_scene = prev.mapToScene(vp.rect().center())
    # image centre in scene coords is (w/2, h/2) of the displayed pixmap
    assert centre_scene.x() == pytest.approx(img.width() / 2, abs=1.5)
    assert centre_scene.y() == pytest.approx(img.height() / 2, abs=1.5)
    # toolbar buttons clamp the same way
    for _ in range(60):
        win._act_zoom_out.trigger()
    QApplication.processEvents()
    assert prev.scale_factor() == pytest.approx(ZOOM_MIN)
    win._act_1to1.trigger()
    QApplication.processEvents()
    assert prev.scale_factor() == pytest.approx(1.0)
    win._act_fit.trigger()
    QApplication.processEvents()
    assert prev.scale_factor() == pytest.approx(fit, rel=1e-6)
    win._act_zoom_in.trigger()
    QApplication.processEvents()
    assert prev.scale_factor() == pytest.approx(min(fit * 1.25, ZOOM_MAX))


def test_pixel_exact_at_1_to_1(qapp, tmp_path):
    # image larger than the (shrunk) viewport so panning is possible
    prev, src = _loaded_preview(qapp, tmp_path, 320, 240)
    prev.resize(250, 150)
    prev.set_zoom_100()
    # the source sits under PROXY_MAX, so at 1:1 the proxy tier is the image;
    # the full tier is exercised by test_full_swap_keeps_view_centre
    # displayed pixmap must equal the pipeline render exactly
    expected = render(linearise(load_jpeg(src)), Edits())
    shown = prev.display_pixmap().toImage()
    assert shown.width() == 320 and shown.height() == 240
    for (x, y) in [(0, 0), (31, 23), (63, 47), (319, 239)]:
        c = shown.pixelColor(x, y)
        e = expected[y, x]
        assert (c.red(), c.green(), c.blue()) == (int(e[0]), int(e[1]), int(e[2])), (x, y)
    # integer pan: scrollbars are ints and grab matches pixmap at offset
    prev.horizontalScrollBar().setValue(5)
    prev.verticalScrollBar().setValue(7)
    grab = prev.viewport().grab().toImage()
    c = grab.pixelColor(10, 10)
    e = expected[7 + 10, 5 + 10]
    assert (c.red(), c.green(), c.blue()) == (int(e[0]), int(e[1]), int(e[2]))
    # transformation hints: Fast at 1:1, Smooth whenever scaled
    def smooth(view):
        return bool(view.renderHints() & QPainter.SmoothPixmapTransform)

    prev.set_zoom_100()
    assert not smooth(prev)
    prev.zoom_by(ZOOM_MAX)
    assert smooth(prev)


def test_picker_emits_source_coords(qapp, tmp_path):
    from PySide6.QtGui import QMouseEvent
    from PySide6.QtCore import QEvent

    prev, _src = _loaded_preview(qapp, tmp_path, 200, 100)
    prev.set_zoom_100()
    prev.set_picker(True)
    hits = []
    prev.picker_clicked.connect(lambda x, y: hits.append((x, y)))
    vp = prev.viewport()
    event = QMouseEvent(
        QEvent.MouseButtonPress,
        QPointF(10.0, 20.0),
        QPointF(10.0, 20.0),
        Qt.LeftButton,
        Qt.LeftButton,
        Qt.NoModifier,
    )
    prev.mousePressEvent(event)
    assert hits, "picker_clicked not emitted"
    x, y = hits[0]
    assert 0 <= x < 200 and 0 <= y < 100
    # proxy tier must not leak: on a big image clicks report source pixels
    prev, _src = _loaded_preview(qapp, tmp_path, 3000, 2000)
    prev.set_picker(True)
    big_hits = []
    prev.picker_clicked.connect(lambda x, y: big_hits.append((x, y)))
    pt = QPoint(790, 300)
    expected = prev.mapToScene(pt)
    assert expected.x() > 2048  # beyond the proxy's extent
    prev.mousePressEvent(
        QMouseEvent(
            QEvent.MouseButtonPress,
            QPointF(pt.x(), pt.y()),
            QPointF(pt.x(), pt.y()),
            Qt.LeftButton,
            Qt.LeftButton,
            Qt.NoModifier,
        )
    )
    assert big_hits
    x, y = big_hits[0]
    assert (x, y) == (round(expected.x()), round(expected.y()))


def test_edits_trigger_proxy_rerender(qapp, tmp_path):
    prev, src = _loaded_preview(qapp, tmp_path, 64, 48)
    before = prev.display_pixmap().toImage()
    prev.set_edits(Edits(exposure_ev=1.0))
    after = prev.display_pixmap().toImage()
    assert before.pixelColor(30, 20) != after.pixelColor(30, 20)
    expected = render(linearise(load_jpeg(src)), Edits(exposure_ev=1.0))
    c = after.pixelColor(30, 20)
    e = expected[20, 30]
    assert (c.red(), c.green(), c.blue()) == (int(e[0]), int(e[1]), int(e[2]))


# -- window-level behaviour ------------------------------------------------------
def _open_first(win):
    item = win._list.item(0)
    assert item is not None
    item.setSelected(True)
    assert _wait(lambda: win._path is not None)


def test_ev_button_updates_sidecar_readout_and_undo(qapp, tmp_path):
    _gradient_jpeg(tmp_path / "a.jpg", 64, 48)
    win = MainWindow()
    win.show()
    win.open_directory(tmp_path)
    _open_first(win)

    win._act_ev_plus.trigger()
    edits_disk, _ = load_sidecar(tmp_path / "a.jpg")
    assert edits_disk.exposure_ev == pytest.approx(1.0 / 3.0)
    raw = json.loads((tmp_path / "a.json").read_text())
    assert raw["version"] == 2
    assert raw["exposure_ev"] == pytest.approx(1.0 / 3.0)
    assert win._lbl_ev.text() == "+0.33 EV"

    win._act_undo.trigger()
    edits_disk, _ = load_sidecar(tmp_path / "a.jpg")
    assert edits_disk == DEFAULT_EDITS
    assert win._lbl_ev.text() == "+0.00 EV"
    assert not win._act_undo.isEnabled()
    win._act_redo.trigger()
    assert win._lbl_ev.text() == "+0.33 EV"


def test_cross_session_undo_floor(qapp, tmp_path):
    """Undo stops at the sidecar baseline, never before it."""
    _gradient_jpeg(tmp_path / "b.jpg", 64, 48)
    save_sidecar(tmp_path / "b.jpg", Edits(exposure_ev=1.0))
    win = MainWindow()
    win.show()
    win.open_directory(tmp_path)
    _open_first(win)

    assert not win._act_undo.isEnabled()  # stack seeded at sidecar state
    win._act_ev_plus.trigger()
    assert win._edits.exposure_ev == pytest.approx(1.0 + 1.0 / 3.0)
    win._act_undo.trigger()
    assert win._edits.exposure_ev == pytest.approx(1.0)
    win._act_undo.trigger()  # no-op at the floor
    assert win._edits.exposure_ev == pytest.approx(1.0)
    assert not win._act_undo.isEnabled()


def test_wheel_zoom_anchors_cursor(qapp, tmp_path):
    prev, _src = _loaded_preview(qapp, tmp_path, 900, 700)
    prev.set_zoom_100()
    pt = QPoint(300, 200)
    before = prev.mapToScene(pt)
    prev._zoom_by_at(1.25, pt)
    after = prev.mapToScene(pt)
    assert (after - before).manhattanLength() <= 1.0


def test_picker_cursor_shape(qapp, tmp_path):
    prev, _src = _loaded_preview(qapp, tmp_path)
    prev.set_picker(True)
    assert prev.viewport().cursor().shape() == Qt.CrossCursor
    prev.set_picker(False)
    assert prev.viewport().cursor().shape() == Qt.ArrowCursor


def test_drag_pan_moves_one_device_pixel_per_cursor_pixel(qapp, tmp_path):
    from PySide6.QtGui import QMouseEvent
    from PySide6.QtCore import QEvent

    prev, _src = _loaded_preview(qapp, tmp_path, 900, 700)
    prev.set_zoom_100()
    prev.zoom_by(2.0)
    hsb = prev.horizontalScrollBar()
    start = hsb.value()
    press = QMouseEvent(
        QEvent.MouseButtonPress, QPointF(400, 300), QPointF(400, 300),
        Qt.LeftButton, Qt.LeftButton, Qt.NoModifier,
    )
    move = QMouseEvent(
        QEvent.MouseMove, QPointF(450, 300), QPointF(450, 300),
        Qt.NoButton, Qt.LeftButton, Qt.NoModifier,
    )
    prev.mousePressEvent(press)
    prev.mouseMoveEvent(move)
    assert hsb.value() == start - 50


def test_full_swap_keeps_view_centre(qapp, tmp_path, monkeypatch):
    # shrink the proxy cap so a 320x240 source still has two tiers
    monkeypatch.setattr("shutterbox.preview.PROXY_MAX", 256)
    prev, _src = _loaded_preview(qapp, tmp_path, 320, 240)
    prev.set_zoom_100()
    assert _wait(lambda: prev.display_pixmap().width() == 320)
    vp = prev.viewport()
    before = prev.mapToScene(vp.rect().center())
    prev.set_edits(Edits(exposure_ev=0.1))  # proxy now; full arrives debounced
    assert _wait(
        lambda: prev.display_pixmap().width() == 320 and prev._item_full.isVisible()
    )
    after = prev.mapToScene(vp.rect().center())
    assert (after - before).manhattanLength() <= 1.0


# -- Stage 2: menus, shortcuts, navigation, zoom controls, sort, refresh ---------

EXPECTED_SHORTCUTS = {
    "_act_open": ["Ctrl+O"],
    "_act_export": ["Ctrl+E"],
    "_act_export_sel": ["Ctrl+Shift+E"],
    "_act_apply_sel": ["Ctrl+Shift+V"],
    "_act_auto_wb": ["A"],
    "_act_quit": ["Ctrl+Q"],
    "_act_undo": ["Ctrl+Z"],
    "_act_redo": ["Ctrl+Shift+Z", "Ctrl+Y"],
    "_act_reset": ["Ctrl+Shift+R"],
    "_act_copy": ["Ctrl+C"],
    "_act_paste": ["Ctrl+V"],
    "_act_delete": ["Del"],
    "_act_picker": ["P"],
    "_act_prev": ["Left"],
    "_act_next": ["Right"],
    "_act_zoom_out": ["Ctrl+-"],
    "_act_fit": ["Ctrl+0"],
    "_act_1to1": ["Ctrl+1"],
    "_act_zoom_in": ["Ctrl+="],
    "_act_ev_minus": ["-"],
    "_act_ev_plus": ["="],
    "_act_k_minus": [","],
    "_act_k_plus": ["."],
    "_act_t_minus": ["["],
    "_act_t_plus": ["]"],
    "_act_c_minus": [";"],
    "_act_c_plus": ["'"],
    "_act_s_minus": ["Alt+Down"],
    "_act_s_plus": ["Alt+Up"],
    "_act_sat_minus": ["Shift+;"],
    "_act_sat_plus": ["Shift+'"],
    "_act_favorite": ["S"],
    "_act_sort": ["Ctrl+Shift+S"],
    "_act_histo": ["Ctrl+H"],
    "_act_protect": ["Ctrl+W"],
    "_act_collapse": ["Ctrl+B"],
    "_act_rot_left": ["Ctrl+Left"],
    "_act_rot_right": ["Ctrl+Right"],
}
# the View > Theme entries are deliberately menu-only: no icons, no shortcuts
NO_SHORTCUT = {"_act_about", "_act_reveal", "_act_theme_light", "_act_theme_dark", "_act_theme_system"}
# the approved menu tree carries no picker entry; it is toolbar-only
TOOLBAR_ONLY = {"_act_picker", "_act_favorite", "_act_filter"}


def _menu_actions(win) -> set:
    actions = set()

    def walk(menu):
        for a in menu.actions():
            if a.isSeparator():
                continue
            sub = a.menu()
            if sub is not None:
                walk(sub)
            else:
                actions.add(a)

    for m in win.menuBar().findChildren(QMenu):
        walk(m)
    return actions


def _window3(qapp, tmp_path):
    for name in ("a.jpg", "b.jpg", "c.jpg"):
        _gradient_jpeg(tmp_path / name)
    win = MainWindow()
    win.show()
    win.open_directory(tmp_path)
    win._list.wait_for_thumbs(30000)
    win._list.select_row(0)
    assert _wait(lambda: win._path is not None)
    return win


def test_every_action_has_menu_entry_and_shortcut(qapp):
    win = MainWindow()
    menus = _menu_actions(win)
    for attr, seqs in EXPECTED_SHORTCUTS.items():
        act = getattr(win, attr)
        if attr not in TOOLBAR_ONLY:
            assert act in menus, f"{attr} has no menu entry"
        got = sorted(s.toString() for s in act.shortcuts())
        assert got == sorted(seqs), (attr, got)
    known = {getattr(win, a): a for a in list(EXPECTED_SHORTCUTS) + list(NO_SHORTCUT)}
    for act in menus:
        name = known.get(act)
        assert name is not None, f"menu action not registered: {act.text()!r}"
        if name not in NO_SHORTCUT and name not in TOOLBAR_ONLY:
            assert act.shortcuts(), f"{name} has no shortcut"


def _click_label(win, label, button=Qt.LeftButton):
    from PySide6.QtGui import QMouseEvent
    from PySide6.QtCore import QEvent

    event = QMouseEvent(
        QEvent.MouseButtonPress,
        QPointF(2.0, 2.0),
        QPointF(2.0, 2.0),
        button,
        button,
        Qt.NoModifier,
    )
    QApplication.sendEvent(label, event)


def test_saturation_and_shadows_shortcut_directions(qapp, tmp_path):
    win = _window3(qapp, tmp_path)
    win._act_sat_minus.trigger()
    assert win._edits.saturation == -10
    win._act_sat_plus.trigger()
    win._act_sat_plus.trigger()
    assert win._edits.saturation == 10
    # Alt+Up steps +10 and Alt+Down steps -10 (plan D13 flips the old pair)
    win._act_s_plus.trigger()
    assert win._edits.shadows == 10
    win._act_s_minus.trigger()
    assert win._edits.shadows == 0


def test_click_value_label_resets_own_row(qapp, tmp_path):
    win = _window3(qapp, tmp_path)
    stack = win._current_stack()
    win._act_ev_plus.trigger()
    win._act_c_plus.trigger()
    depth = len(stack._items)
    assert win._edits.exposure_ev != 0 and win._edits.contrast != 0
    _click_label(win, win._lbl_ev, button=Qt.RightButton)
    assert win._edits.exposure_ev != 0, "only the left button resets"
    _click_label(win, win._lbl_ev)
    assert win._edits.exposure_ev == 0.0
    assert win._edits.contrast != 0, "reset must touch only its own row"
    assert len(stack._items) == depth + 1, "one undo entry per reset"
    edits_disk, _ = load_sidecar(win._path)
    assert edits_disk.exposure_ev == 0.0
    win.undo()
    assert win._edits.exposure_ev != 0.0


def test_click_k_and_tint_labels_reset_manifold_rows(qapp, tmp_path):
    win = _window3(qapp, tmp_path)
    win._act_k_plus.trigger()
    win._act_t_plus.trigger()
    assert win._edits.temperature_k != K_DEFAULT
    _click_label(win, win._lbl_k)
    assert win._edits.temperature_k == K_DEFAULT
    assert win._edits.tint != 0, "K reset must keep the tint row"
    _click_label(win, win._lbl_tint)
    assert win._edits.tint == 0


def test_click_neutral_label_is_no_op(qapp, tmp_path):
    win = _window3(qapp, tmp_path)
    stack = win._current_stack()
    depth = len(stack._items)
    _click_label(win, win._lbl_ev)
    _click_label(win, win._lbl_k)
    _click_label(win, win._lbl_sat)
    assert len(stack._items) == depth, "no undo entry for a neutral row"
    assert not sidecar_path(win._path).exists(), "no sidecar write for a no-op"


def _export_opts(dst):
    return {
        "fmt": "JPEG",
        "quality": 90,
        "downscale": False,
        "cap": None,
        "dst_dir": dst,
        "passthrough": False,
    }


def test_export_progress_widgets_track_and_cancel(qapp, tmp_path, monkeypatch):
    win = _window3(qapp, tmp_path)
    summaries = []
    monkeypatch.setattr(
        QMessageBox, "information", staticmethod(lambda *a, **k: summaries.append(a[2]))
    )
    targets = [str(tmp_path / n) for n in ("a.jpg", "b.jpg", "c.jpg")]
    win._export_pool.setMaxThreadCount(1)
    assert not win._export_bar.isVisible()
    assert not win._export_cancel.isVisible()
    win._start_export_batch(targets, _export_opts(tmp_path / "dst"))
    assert win._export_bar.isVisible()
    assert win._export_cancel.isVisible()
    assert (win._export_bar.maximum(), win._export_bar.value()) == (3, 0)
    # the progress widgets are not the message area: showMessage cannot stomp
    before = win._export_bar.value()
    win.statusBar().showMessage("unrelated", 5000)
    assert win._export_bar.value() == before
    assert win._export_bar.text() == f"Exporting {before}/3"
    win._export_cancel.click()
    assert not win._export_cancel.isEnabled()
    assert _wait(lambda: not win._export_running, 30000)
    assert summaries and "cancelled" in summaries[0]
    assert not win._export_bar.isVisible()
    assert not win._export_cancel.isVisible()


def test_cancel_with_empty_queue_finishes_and_hides(qapp, tmp_path, monkeypatch):
    win = _window3(qapp, tmp_path)
    monkeypatch.setattr(
        QMessageBox, "information", staticmethod(lambda *a, **k: None)
    )
    win._export_pool.setMaxThreadCount(1)
    win._start_export_batch([str(tmp_path / "a.jpg")], _export_opts(tmp_path / "dst"))
    agg = win._export_agg
    assert (agg["next"], agg["total"]) == (1, 1), "nothing queued, one in flight"
    win._export_cancel.click()
    assert _wait(lambda: not win._export_running, 30000)
    assert not win._export_bar.isVisible()
    assert not win._export_cancel.isVisible()


def test_histogram_matches_numpy_reference():
    from shutterbox import histogram

    rng = np.random.default_rng(7)
    frame = rng.integers(0, 256, size=(37, 53, 3), dtype=np.uint8)
    got = histogram.rgb_counts(frame)
    for c in range(3):
        want, _ = np.histogram(frame[:, :, c].ravel(), bins=64, range=(0, 256))
        assert np.array_equal(got[c], want), f"channel {c}"
    big = rng.integers(0, 256, size=(400, 400, 3), dtype=np.uint8)
    got_big = histogram.rgb_counts(big)
    assert all(
        got_big[c].sum() <= histogram.MAX_SAMPLES for c in range(3)
    ), "subsampling cap is per pixel, not per channel"


def _img_bytes(img):
    return bytes(img.convertToFormat(QImage.Format_RGB32).constBits())


def test_histogram_toggle_repaints_the_viewport(qapp, tmp_path):
    """Toggling the overlay must schedule a viewport repaint.

    The overlay paints from the view's paintEvent onto the viewport, which
    occludes it, so dirtying only the view left the corner stale until some
    other event (a resize) repainted the viewport.
    """
    from PySide6.QtCore import QObject

    win = _window3(qapp, tmp_path)
    prev = win._preview
    vp = prev.viewport()
    QApplication.processEvents()  # flush pending setup paints
    painted = []

    class Counter(QObject):
        def eventFilter(self, obj, ev):
            if ev.type() == QEvent.Paint:
                painted.append(obj)
            return False

    counter = Counter()  # kept alive: the filter dies with its Python owner
    vp.installEventFilter(counter)
    win._act_histo.setChecked(True)
    QApplication.processEvents()
    assert vp in painted, "toggle must repaint the viewport without a resize"


def test_histogram_overlay_pins_bottom_right(qapp, tmp_path):
    from shutterbox.preview import HIST_H, HIST_MARGIN, HIST_W

    win = _window3(qapp, tmp_path)
    prev = win._preview

    def corner():
        vp = prev.viewport()
        rect = QRect(
            vp.width() - HIST_MARGIN - HIST_W,
            vp.height() - HIST_MARGIN - HIST_H,
            HIST_W,
            HIST_H,
        )
        return _img_bytes(vp.grab().toImage().copy(rect))

    win._act_histo.setChecked(True)
    QApplication.processEvents()
    on = corner()
    win._act_histo.setChecked(False)
    QApplication.processEvents()
    off = corner()
    assert on != off, "histogram overlay not drawn when enabled"
    # the panel stays pinned to the view corner after a zoom change
    prev.set_zoom_100()
    QApplication.processEvents()
    win._act_histo.setChecked(True)
    QApplication.processEvents()
    on_zoom = corner()
    win._act_histo.setChecked(False)
    QApplication.processEvents()
    assert on_zoom != corner()


def test_sidecar_favorite_round_trip(tmp_path):
    from shutterbox.sidecar import load as load_edits_only
    from shutterbox.sidecar import load_full, save as save_sc

    p = tmp_path / "a.jpg"
    save_sc(p, DEFAULT_EDITS)
    raw = json.loads(sidecar_path(p).read_text())
    assert "favorite" not in raw, "false favorite stays out of the payload"
    assert load_full(p)[1] is False
    save_sc(p, DEFAULT_EDITS, True)
    assert load_full(p)[1] is True
    raw = json.loads(sidecar_path(p).read_text())
    del raw["favorite"]  # simulate a sidecar written before the key existed
    sidecar_path(p).write_text(json.dumps(raw))
    assert load_full(p)[1] is False
    edits, warn = load_edits_only(p)
    assert warn is None and edits == DEFAULT_EDITS


def test_favorite_shortcut_writes_sidecar_and_swaps_icon(qapp, tmp_path):
    from shutterbox import icons as icons_mod

    win = _window3(qapp, tmp_path)
    path = win._path
    assert not sidecar_path(path).exists()
    win._act_favorite.trigger()
    raw = json.loads(sidecar_path(path).read_text())
    assert raw["favorite"] is True
    assert raw["exposure_ev"] == 0.0, "favoriting must not touch the edits"
    assert (
        win._act_favorite.icon().cacheKey()
        == icons_mod.icon("star-filled").cacheKey()
    )
    win._act_favorite.trigger()
    assert "favorite" not in json.loads(sidecar_path(path).read_text())
    assert win._act_favorite.icon().cacheKey() == icons_mod.icon("star").cacheKey()


def test_favorite_survives_edit_commit_and_reset(qapp, tmp_path):
    win = _window3(qapp, tmp_path)
    win._act_favorite.trigger()
    win._act_ev_plus.trigger()
    raw = json.loads(sidecar_path(win._path).read_text())
    assert raw["favorite"] is True and raw["exposure_ev"] != 0.0
    win._act_reset.trigger()
    raw = json.loads(sidecar_path(win._path).read_text())
    assert raw["favorite"] is True, "reset edits keeps the favorite"


def test_filter_hides_non_favorites_and_moves_current(qapp, tmp_path):
    win = _window3(qapp, tmp_path)
    win._set_favorite(str(tmp_path / "c.jpg"), True)
    win._act_filter.setChecked(True)
    assert win._list.visible_paths() == [str(tmp_path / "c.jpg")]
    assert win._path == str(tmp_path / "c.jpg")
    assert win._lbl_num.text() == "1/1"
    win._act_filter.setChecked(False)
    assert len(win._list.visible_paths()) == 3


def test_filter_prefers_favorite_above(qapp, tmp_path):
    win = _window3(qapp, tmp_path)
    win._set_favorite(str(tmp_path / "a.jpg"), True)
    win._set_favorite(str(tmp_path / "c.jpg"), True)
    win._list.select_row(1)
    assert win._path == str(tmp_path / "b.jpg")
    win._act_filter.setChecked(True)
    assert win._path == str(tmp_path / "a.jpg"), "upward scan comes first"


def test_filter_zero_favorites_clears_current(qapp, tmp_path):
    win = _window3(qapp, tmp_path)
    win._act_filter.setChecked(True)
    assert win._list.visible_paths() == []
    assert win._path is None
    assert win.statusBar().currentMessage() == "0 favorites in this folder"
    assert win._lbl_num.text() == "–/–"
    win._act_filter.setChecked(False)
    assert len(win._list.visible_paths()) == 3


def test_protect_curve_pins_and_shapes():
    from shutterbox.pipeline import protect_curve

    xs = np.linspace(0.0, 1.0, 1001).astype(np.float32)
    frame = np.stack([xs] * 3, axis=-1)[None, :, :]
    y_up = protect_curve(frame, np.array([4.0] * 3, np.float32), 0.75)[0, :, 0]
    assert y_up[0] == 0.0 and y_up[-1] == 1.0
    assert np.all(np.diff(y_up) >= 0)
    assert y_up[:-1].max() < 1.0, "+EV must not flat-clip below pure white"
    y_dn = protect_curve(frame, np.array([0.25] * 3, np.float32), 0.75)[0, :, 0]
    assert y_dn[0] == 0.0 and y_dn[-1] == 1.0
    assert np.all(np.diff(y_dn) >= 0)
    x99 = np.array([[[0.99, 0.99, 0.99]]], np.float32)
    y99 = protect_curve(x99, np.array([0.25] * 3, np.float32), 0.75)[0, 0, 0]
    assert y99 >= 0.98


def test_render_linear_protection_moves_only_highlights():
    lin = np.linspace(0.0, 1.0, 256, dtype=np.float32)
    frame = np.stack([lin] * 3, axis=-1)[None, :, :]
    plain = render_linear(frame, Edits(exposure_ev=1.0))[0, :, 0]
    prot = render_linear(
        frame, Edits(exposure_ev=1.0, protect_knee=PROTECT_KNEE)
    )[0, :, 0]
    assert np.allclose(prot[:96], plain[:96]), "below the knee stays the multiply"
    assert plain[200] > 1.0 and prot[200] <= 1.0 and prot[200] < plain[200]
    assert prot[255] == 1.0
    ident = render_linear(frame, Edits(exposure_ev=1.0, protect_knee=None))
    assert np.allclose(ident[0, :, 0], plain)
    off = render_linear(frame, Edits(protect_knee=PROTECT_KNEE))
    assert np.allclose(off[0], frame[0]), "protection alone is identity"


def test_protect_knee_sidecar_undo_reset(qapp, tmp_path):
    win = _window3(qapp, tmp_path)
    path = win._path
    win._act_protect.trigger()
    assert win._edits.protect_knee == PROTECT_KNEE
    raw = json.loads(sidecar_path(path).read_text())
    assert raw["protect_knee"] == PROTECT_KNEE
    win.undo()
    assert win._edits.protect_knee is None
    assert "protect_knee" not in json.loads(sidecar_path(path).read_text())
    win.redo()
    assert win._edits.protect_knee == PROTECT_KNEE
    win._act_reset.trigger()
    assert win._edits.protect_knee is None
    assert "protect_knee" not in json.loads(sidecar_path(path).read_text())


def test_protect_knee_copied_with_edits(qapp, tmp_path):
    win = _window3(qapp, tmp_path)
    win._act_protect.trigger()
    win._act_copy.trigger()
    win._list.select_row(1)
    assert win._edits.protect_knee is None
    win._act_paste.trigger()
    raw = json.loads(sidecar_path(win._list.path_of(1)).read_text())
    assert raw.get("protect_knee") == PROTECT_KNEE


def test_protection_only_sidecar_marks_edited(qapp, tmp_path):
    from shutterbox.sidecar import save as save_sc

    save_sc(tmp_path / "a.jpg", Edits(protect_knee=PROTECT_KNEE))
    win = _window3(qapp, tmp_path)
    assert str(tmp_path / "a.jpg") in win._list._edited


def test_protect_check_state_follows_image(qapp, tmp_path):
    win = _window3(qapp, tmp_path)
    win._act_protect.trigger()
    assert win._act_protect.isChecked()
    win._list.select_row(1)
    assert not win._act_protect.isChecked()
    win._list.select_row(0)
    assert win._act_protect.isChecked()


def test_protected_export_differs_in_highlights(qapp, tmp_path, monkeypatch):
    from PIL import Image as PILImage

    monkeypatch.setattr(QMessageBox, "information", staticmethod(lambda *a, **k: None))
    win = _window3(qapp, tmp_path)
    win._act_ev_plus.trigger()
    dst1 = tmp_path / "d1"
    dst2 = tmp_path / "d2"
    win._act_protect.trigger()
    win._start_export_batch([win._path], _export_opts(dst1))
    assert _wait(lambda: not win._export_running, 30000)
    win._act_protect.trigger()
    win._start_export_batch([win._path], _export_opts(dst2))
    assert _wait(lambda: not win._export_running, 30000)
    a = np.asarray(PILImage.open(dst1 / "a.jpg").convert("RGB"), np.int16)
    b = np.asarray(PILImage.open(dst2 / "a.jpg").convert("RGB"), np.int16)
    assert np.abs(a - b).max() > 8


def test_export_all_scope_snapshots_at_click(qapp, tmp_path, monkeypatch):
    from shutterbox import exporter as exporter_mod
    from shutterbox.exportdialog import ExportDialog

    dst = tmp_path / "dst"
    recorded = []
    win = _window3(qapp, tmp_path)
    win._set_favorite(str(tmp_path / "a.jpg"), True)
    win._act_filter.setChecked(True)
    monkeypatch.setattr(ExportDialog, "exec", lambda self: 1)
    monkeypatch.setattr(
        ExportDialog,
        "values",
        lambda self: {
            "fmt": "JPEG",
            "quality": 90,
            "downscale": False,
            "cap": None,
            "dst_dir": dst,
            "passthrough": False,
        },
    )
    monkeypatch.setattr(QMessageBox, "information", staticmethod(lambda *a, **k: None))
    real_start = win._start_export_batch

    def spy(targets, opts):
        recorded.append(list(targets))
        return real_start(targets, opts)

    monkeypatch.setattr(win, "_start_export_batch", spy)
    real_export = exporter_mod.export

    def slow_export(*a, **k):
        time.sleep(0.3)
        return real_export(*a, **k)

    monkeypatch.setattr(exporter_mod, "export", slow_export)
    win._export_all()
    assert recorded == [[str(tmp_path / "a.jpg")]]
    win._act_filter.setChecked(False)  # mid-batch: the scope must not change
    assert _wait(lambda: not win._export_running, 30000)
    assert sorted(p.name for p in dst.iterdir()) == ["a.jpg"]


def _gold_pixel_count(img) -> int:
    n = 0
    for y in range(img.height()):
        for x in range(img.width()):
            c = QColor(img.pixel(x, y))
            if (
                abs(c.red() - 255) <= 8
                and abs(c.green() - 194) <= 8
                and abs(c.blue() - 75) <= 8
            ):
                n += 1
    return n


def test_favorite_badge_pixels_and_click(qapp, tmp_path):
    from PySide6.QtGui import QMouseEvent

    win = _window3(qapp, tmp_path)
    item_b = win._list._by_path[str(tmp_path / "b.jpg")]

    def gold_count():
        pm = item_b.icon().pixmap(QSize(200, 100))
        return _gold_pixel_count(pm.toImage().convertToFormat(QImage.Format_RGB32))

    assert gold_count() == 0, "unfavorite badge carries no gold"
    rect = win._list.visualItemRect(item_b)
    pos = QPointF(rect.right() - 2 - 8, rect.top() + 2 + 8)
    event = QMouseEvent(
        QEvent.MouseButtonPress, pos, pos, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier
    )
    win._list.mousePressEvent(event)
    raw = json.loads(sidecar_path(tmp_path / "b.jpg").read_text())
    assert raw["favorite"] is True
    assert win._path == str(tmp_path / "a.jpg"), "badge click must not move selection"
    assert gold_count() > 0, "badge not recomposed after the favorite flip"


def test_sort_setting_parses_ini_strings(qapp):
    # regression: Qt's ini reader returns "false" as a *string* and
    # bool("false") is True, which silently inverted the sort order
    s = QSettings()
    for raw, expected in (("false", False), ("true", True), ("TRUE", True), (True, True), (False, False)):
        s.setValue(SORT_BY_FILENAME_KEY, raw)
        s.sync()
        assert sort_by_filename_enabled() is expected, raw
    s.remove(SORT_BY_FILENAME_KEY)
    s.sync()
    assert sort_by_filename_enabled() is False


def test_navigation_wraps_both_ways_and_single_selects(qapp, tmp_path):
    win = _window3(qapp, tmp_path)
    assert win._path.endswith("a.jpg")
    win._nav(1)
    assert win._path.endswith("b.jpg")
    win._nav(1)
    assert win._path.endswith("c.jpg")
    win._nav(1)  # wrap at the end opens the first
    assert win._path.endswith("a.jpg")
    win._nav(-1)  # wrap at the start opens the last
    assert win._path.endswith("c.jpg")
    assert len(win._list.selectedItems()) == 1
    assert win._list.currentRow() == 2
    assert win._lbl_num.text() == "3/3"
    # regression gate: a single-column list does not consume Left/Right
    from PySide6.QtCore import QEvent
    from PySide6.QtGui import QKeyEvent

    win._list.setFocus()
    QApplication.processEvents()
    QApplication.postEvent(
        win._list, QKeyEvent(QEvent.KeyPress, Qt.Key_Right, Qt.NoModifier)
    )
    QApplication.processEvents()
    assert win._path.endswith("a.jpg")  # wraps at the end
    QApplication.postEvent(
        win._list, QKeyEvent(QEvent.KeyPress, Qt.Key_Left, Qt.NoModifier)
    )
    QApplication.processEvents()
    assert win._path.endswith("c.jpg")  # wraps at the start


def test_delete_selects_successor_without_wrap(qapp, tmp_path):
    win = _window3(qapp, tmp_path)
    trash = tmp_path / "trash"
    win._trash_root = trash
    win._list.select_row(0)
    assert _wait(lambda: win._path is not None)
    win._act_delete.trigger()
    assert _wait(lambda: win._path is not None and win._path.endswith("b.jpg"))
    assert win._path.endswith("b.jpg")
    assert win._lbl_num.text() == "1/2"
    # deleting the last row stays at the removal point (no wrap to the first)
    win._list.select_row(1)
    assert _wait(lambda: win._path.endswith("c.jpg"))
    win._act_delete.trigger()
    assert _wait(lambda: win._path is not None and win._path.endswith("b.jpg"))
    assert win._path.endswith("b.jpg")
    assert win._lbl_num.text() == "1/1"


def test_open_image_pushes_edits_no_bleed(qapp, tmp_path):
    win = _window3(qapp, tmp_path)
    win._act_ev_plus.trigger()
    win._act_ev_plus.trigger()  # a.jpg now carries +2/3 EV
    assert _wait(lambda: load_sidecar(tmp_path / "a.jpg")[0].exposure_ev == 2 / 3)
    win._nav(1)  # open b.jpg
    assert _wait(lambda: win._path.endswith("b.jpg") and win._preview.linear_full() is not None)
    assert _wait(lambda: win._preview._lin_proxy is not None)
    QApplication.processEvents()
    # the preview must render b.jpg through b.jpg's own (default) edits
    assert win._preview._edits == Edits()
    expected = render(win._preview._lin_proxy, Edits())
    got = win._preview.display_pixmap().toImage().convertToFormat(
        QImage.Format_RGB888
    )
    from shutterbox.preview import _pixmap_from_uint8

    exp = _pixmap_from_uint8(expected).toImage().convertToFormat(
        QImage.Format_RGB888
    )
    assert got == exp
    # and the check discriminates: a's edits would render b.jpg differently
    assert not np.array_equal(
        render(win._preview._lin_proxy, Edits(exposure_ev=2 / 3)), expected
    )


def _write_capture_jpeg(path, when: str | None):
    import subprocess

    x = np.linspace(0, 255, 60, dtype=np.uint8)
    arr = np.stack([np.tile(x, (40, 1))] * 1 + [np.tile(x, (40, 1)) // 2] + [np.full((40, 60), 128, np.uint8)], -1).astype(np.uint8)
    Image.fromarray(arr).save(path, quality=95)
    if when is not None:
        # exiftool writes the tag into the EXIF IFD the way a camera would;
        # PIL's in-memory sub-IFD is not serialised on save.
        subprocess.run(
            ["exiftool", "-overwrite_original", f"-DateTimeOriginal={when}", str(path)],
            capture_output=True, text=True, check=True,
        )


def test_sort_capture_time_default_and_toggle(qapp, tmp_path):
    _write_capture_jpeg(tmp_path / "b.jpg", "2020:01:01 10:00:00")
    _write_capture_jpeg(tmp_path / "a.jpg", "2021:01:01 10:00:00")
    _write_capture_jpeg(tmp_path / "c.jpg", "2021:01:01 10:00:00")  # tie on time
    lst = ImageList()
    assert lst.open_directory(tmp_path) == 3
    # Rev 6: capture-time keys arrive on a worker; the list shows filename
    # order first and reshuffles once the batch lands
    capture_order = ["b.jpg", "a.jpg", "c.jpg"]
    assert _wait(
        lambda: [lst.item(i).text() for i in range(lst.count())] == capture_order
    ), "capture-time reshuffle never landed"
    names = [lst.item(i).text() for i in range(lst.count())]
    # equal timestamps tie-break on natural filename: a before c
    assert names == ["b.jpg", "a.jpg", "c.jpg"]
    # toggle flips to filename order and persists across windows
    win = MainWindow()
    win.open_directory(tmp_path)
    QApplication.processEvents()
    win._act_sort.setChecked(True)
    QApplication.processEvents()
    names = [win._list.item(i).text() for i in range(win._list.count())]
    assert names == ["a.jpg", "b.jpg", "c.jpg"]
    win2 = MainWindow()
    assert win2._act_sort.isChecked() is True
    win2._act_sort.setChecked(False)
    QApplication.processEvents()
    assert sort_by_filename_enabled() is False


def test_sort_batch_matches_per_file_and_falls_back(qapp, tmp_path, monkeypatch):
    from shutterbox import exporter

    _write_capture_jpeg(tmp_path / "a.jpg", "2021:06:01 08:00:00")
    _write_capture_jpeg(tmp_path / "b.jpg", None)
    _write_capture_jpeg(tmp_path / "c.jpg", "2019:06:01 08:00:00")
    paths = [tmp_path / n for n in ("a.jpg", "b.jpg", "c.jpg")]
    batch = exporter.capture_times_batch(paths)
    per_file = [exporter.capture_time(p) for p in paths]
    assert batch == per_file
    assert batch[0] is not None and batch[2] is not None and batch[1] is None

    monkeypatch.setattr(exporter, "exiftool_available", lambda: False)
    lst = ImageList()
    messages: list[str] = []
    lst.status.connect(messages.append)
    lst.open_directory(tmp_path)
    names = [lst.item(i).text() for i in range(lst.count())]
    assert names == ["a.jpg", "b.jpg", "c.jpg"]  # natural fallback
    assert any("exiftool" in m for m in messages)


def test_refresh_keeps_current_and_nearest_row(qapp, tmp_path):
    win = _window3(qapp, tmp_path)
    win._list.select_row(1)
    assert _wait(lambda: win._path.endswith("b.jpg"))
    win.open_directory(tmp_path)  # rescan: b still there
    QApplication.processEvents()
    assert win._path.endswith("b.jpg")
    assert win._lbl_num.text() == "2/3"
    (tmp_path / "b.jpg").unlink()  # gone on the next rescan
    win.open_directory(tmp_path)
    QApplication.processEvents()
    assert win._path.endswith("c.jpg")  # min(old row 1, count-1 1) = row 1
    assert win._lbl_num.text() == "2/2"


def _rect_jpeg(path, w: int, h: int) -> Path:
    x = np.linspace(0, 255, w, dtype=np.uint8)
    y = np.linspace(0, 255, h, dtype=np.uint8)
    arr = np.stack(
        [np.tile(x, (h, 1)), np.tile(y[:, None], (1, w)), np.full((h, w), 128, np.uint8)],
        -1,
    ).astype(np.uint8)
    Image.fromarray(arr).save(path, quality=95)
    return path


# -- icons: contrast/shadows glyphs (Rev 6 decision 8) --------------------------
def _icon_bytes(name: str, size: int = 32) -> np.ndarray:
    img = icon(name).pixmap(size, size).toImage().convertToFormat(QImage.Format_RGBA8888)
    return np.frombuffer(img.bits(), np.uint8).copy()


def test_contrast_shadows_icons_distinct_and_palette_aware(qapp):
    names = [
        "contrast-plus",
        "contrast-minus",
        "shadows-plus",
        "shadows-minus",
        "plus",
        "minus",
    ]
    arrs = {n: _icon_bytes(n) for n in names}
    for i, a in enumerate(names):
        for b in names[i + 1 :]:
            assert not np.array_equal(arrs[a], arrs[b]), f"{a} == {b}"
    # the perimeter carries currentColor: dark palette must change the render
    orig = qapp.palette()
    dark = QPalette(orig)
    dark.setColor(
        QPalette.ColorGroup.Active, QPalette.ColorRole.ButtonText, QColor(240, 240, 240)
    )
    qapp.setPalette(dark)
    icons_refresh()
    try:
        for n in names:
            assert not np.array_equal(arrs[n], _icon_bytes(n)), f"{n} ignores palette"
    finally:
        qapp.setPalette(orig)
        icons_refresh()


def test_readout_labels_signed_and_fixed_width(qapp, tmp_path):
    win = _window3(qapp, tmp_path)

    def set_strength(which, value):
        cur = win._edits.contrast if which == "c" else win._edits.shadows
        step = win._step_contrast if which == "c" else win._step_shadows
        inc = CONTRAST_STEP if which == "c" else SHADOWS_STEP
        step((value - cur) // inc)

    # signed format: bare 0 at identity, sign only when non-zero
    assert win._lbl_c.text() == "0"
    assert win._lbl_s.text() == "0"
    set_strength("c", 10)
    set_strength("s", -10)
    assert win._lbl_c.text() == "+10"
    assert win._lbl_s.text() == "-10"
    QApplication.processEvents()

    # the reserved box never changes width across the whole sweep,
    # including sign flips and the extremes
    widths = {win._lbl_c.width(), win._lbl_s.width()}
    assert 0 not in widths
    for value in (-100, 90, -90, 0, 100, 0):
        set_strength("c", value)
        set_strength("s", value)
        QApplication.processEvents()
        assert {win._lbl_c.width(), win._lbl_s.width()} == widths
    # the other readouts keep their reserved boxes too
    win._step_exposure(15)
    win._step_tint(15)
    QApplication.processEvents()
    assert win._lbl_ev.text() == "+5.00 EV"
    assert win._lbl_tint.text() == "+150"
    # saturation: signed, fixed width across the -3..+3 sweep
    assert win._lbl_sat.text() == "0"
    win._step_saturation(3)
    assert win._lbl_sat.text() == "+30"
    QApplication.processEvents()
    sat_width = win._lbl_sat.width()
    for delta in (-3, 3, -10, 10):
        win._step_saturation(delta)
        QApplication.processEvents()
        assert win._lbl_sat.width() == sat_width
    assert win._lbl_sat.text() == "+30"


def test_app_icon_and_about_pixmap(qapp):
    win = MainWindow()
    try:
        assert not win.windowIcon().isNull()
        pm = win.windowIcon().pixmap(64, 64)
        assert not pm.isNull() and pm.width() == 64
        assert not win._about_box().iconPixmap().isNull()
    finally:
        win.close()


def test_delete_button_off_toolbar(qapp, tmp_path):
    win = _window3(qapp, tmp_path)
    assert win._act_delete not in win._tb.actions()
    assert win._act_delete in _menu_actions(win)


def test_toolbar_cluster_arrangement(qapp, tmp_path):
    from PySide6.QtWidgets import QWidgetAction

    win = _window3(qapp, tmp_path)
    acts = [a for a in win._tb.actions() if a is not None]
    assert win._act_rot_left not in acts
    assert win._act_rot_right not in acts
    # open and export sit adjacent, no separator between them
    o = acts.index(win._act_open)
    e = acts.index(win._act_export)
    assert not any(a.isSeparator() for a in acts[o:e])
    # cluster order: EV, K, tint, WB tools, contrast
    assert (
        acts.index(win._act_ev_minus)
        < acts.index(win._act_k_minus)
        < acts.index(win._act_t_minus)
        < acts.index(win._act_picker)
        < acts.index(win._act_auto_wb)
        < acts.index(win._act_c_minus)
    )

    def readout(minus, plus, label, sep, between=None):
        i = acts.index(minus)
        assert acts[i + 1] is plus  # the step buttons sit adjacent
        label_act = next(
            a for a in acts
            if isinstance(a, QWidgetAction) and a.defaultWidget() is label
        )
        assert acts.index(label_act) == i + 2  # value label after them
        nxt = i + 3
        if between is not None:
            assert acts[nxt] is between  # rides in the cluster after the label
            nxt += 1
        assert acts[nxt].isSeparator() is sep

    readout(
        win._act_ev_minus,
        win._act_ev_plus,
        win._lbl_ev,
        True,
        between=win._act_protect,
    )
    readout(win._act_k_minus, win._act_k_plus, win._lbl_k, True)
    readout(win._act_t_minus, win._act_t_plus, win._lbl_tint, True)
    # the WB tools pair carries no separator inside, and is fenced by one
    i_t = acts.index(win._act_t_minus)
    i_c = acts.index(win._act_c_minus)
    assert not any(a.isSeparator() for a in acts[i_t + 4 : i_c - 1])
    assert acts[i_c - 1].isSeparator()


def test_space_hold_is_exactly_two_events(qapp, tmp_path):
    win = _window3(qapp, tmp_path)
    prev = win._preview
    assert _wait(lambda: prev._lin_proxy is not None)
    win._step_contrast(5)  # edited view must differ from the compare view
    QApplication.processEvents()
    edited = prev._item_proxy.pixmap().toImage()

    toggles = {True: 0, False: 0}
    real = prev.set_compare

    def spy(on):
        result = real(on)
        if result:
            toggles[on] += 1
        return result

    prev.set_compare = spy
    try:
        QApplication.sendEvent(
            win, QKeyEvent(QEvent.KeyPress, Qt.Key_Space, Qt.NoModifier)
        )
        for _ in range(50):
            QApplication.sendEvent(
                win,
                QKeyEvent(
                    QEvent.KeyPress, Qt.Key_Space, Qt.NoModifier, autorep=True
                ),
            )
        assert win._compare_active
        assert prev._item_proxy.pixmap().toImage() == win._preview._compare_pixmap.toImage()
        QApplication.sendEvent(
            win, QKeyEvent(QEvent.KeyRelease, Qt.Key_Space, Qt.NoModifier)
        )
    finally:
        prev.set_compare = real
    assert not win._compare_active
    assert toggles == {True: 1, False: 1}
    assert prev._compare_pixmap is None
    assert prev._item_proxy.pixmap().toImage() == edited


def test_compare_survives_async_redisplay(qapp, tmp_path):
    # regression: async completions (the sharpening-proxy swap, the full-res
    # render landing) used to overwrite the compare pixmap mid-hold, so the
    # view reverted to the edited image ~0.5 s after the press
    win = _window3(qapp, tmp_path)
    prev = win._preview
    assert _wait(lambda: prev._lin_proxy is not None and prev._lin_full is not None)
    win._step_contrast(5)  # edited view must differ from the compare view
    QApplication.processEvents()
    QApplication.sendEvent(
        win, QKeyEvent(QEvent.KeyPress, Qt.Key_Space, Qt.NoModifier)
    )
    assert win._compare_active
    cmp_img = prev._compare_pixmap.toImage()
    # sharpening-swap path: a proxy redraw mid-hold keeps the compare view
    prev._render_proxy()
    assert prev._item_proxy.pixmap().toImage() == cmp_img
    # full-res landing path: deferred until the release
    arr = np.full(
        (prev._lin_full.shape[0], prev._lin_full.shape[1], 3), 128, np.uint8
    )
    prev._on_full(prev._gen, prev._edits_gen, arr)
    assert not prev._item_full.isVisible()
    assert prev._item_proxy.pixmap().toImage() == cmp_img
    QApplication.sendEvent(
        win, QKeyEvent(QEvent.KeyRelease, Qt.Key_Space, Qt.NoModifier)
    )
    assert not win._compare_active
    assert prev._item_full.isVisible()  # deferred full view restored on release


def test_compare_resets_on_deactivate_and_modal(qapp, tmp_path):
    win = _window3(qapp, tmp_path)
    assert _wait(lambda: win._preview._lin_proxy is not None)
    QApplication.sendEvent(
        win, QKeyEvent(QEvent.KeyPress, Qt.Key_Space, Qt.NoModifier)
    )
    assert win._compare_active
    handle = win.windowHandle()
    assert handle is not None
    handle.isActive = lambda: False  # offscreen state is not activation
    handle.activeChanged.emit()
    assert not win._compare_active
    QApplication.sendEvent(
        win, QKeyEvent(QEvent.KeyPress, Qt.Key_Space, Qt.NoModifier)
    )
    assert win._compare_active
    win._before_modal()
    assert not win._compare_active


def _has_dot(win, path) -> bool:
    """True when the row icon carries the orange edited-corner dot."""
    item = win._list._by_path.get(str(path))
    assert item is not None
    pm = item.icon().pixmap(160, 160)
    img = pm.toImage().convertToFormat(QImage.Format_RGB32)
    arr = np.frombuffer(img.bits(), np.uint8).reshape(img.height(), img.width(), 4)
    b, g, r = arr[..., 0].astype(int), arr[..., 1].astype(int), arr[..., 2].astype(int)
    return bool(((abs(b) < 12) & (abs(g - 140) < 24) & (abs(r - 255) < 12)).any())


def test_marker_recomposes_after_eviction_on_every_mutation_path(qapp, tmp_path):
    """Rev 6 decision 7: an edit whose thumb was LRU-evicted still recomposes
    the dot, because refresh_marker re-queues the miss instead of dropping it.
    Covered for every path that writes a sidecar."""
    a = _rect_jpeg(tmp_path / "a.jpg", 200, 100)
    _rect_jpeg(tmp_path / "b.jpg", 200, 100)
    _rect_jpeg(tmp_path / "c.jpg", 200, 100)
    win = MainWindow()
    win.show()
    win.open_directory(tmp_path)
    win._list.wait_for_thumbs(30000)
    QApplication.processEvents()
    win._list.select_row(0)
    assert _wait(lambda: win._path == str(a))

    def mutate_and_expect(label, trigger, want_dot):
        win._list._cache.pop(str(a), None)  # simulate an LRU eviction
        trigger()
        assert win._list.wait_for_thumbs(30000)
        QApplication.processEvents()
        if not _wait(lambda: _has_dot(win, a) is want_dot):
            from shutterbox.sidecar import load as load_sidecar_dbg

            assert False, (
                f"dot {want_dot} never landed after {label}: "
                f"sidecar={load_sidecar_dbg(a)} "
                f"edited={str(a) in win._list._edited} "
                f"cached={str(a) in win._list._cache} "
                f"dot={_has_dot(win, a)}"
            )

    mutate_and_expect("c_plus", win._act_c_plus.trigger, True)
    mutate_and_expect("undo", win.undo, False)
    mutate_and_expect("redo", win.redo, True)
    win._act_copy.trigger()
    mutate_and_expect("paste", win._act_paste.trigger, True)
    win._list.clearSelection()
    win._list.item(0).setSelected(True)
    win._list.item(1).setSelected(True)
    mutate_and_expect("apply_sel", win._act_apply_sel.trigger, True)
    mutate_and_expect("reset", win._act_reset.trigger, False)
    mutate_and_expect("auto_wb", win._act_auto_wb.trigger, True)
    win.close()


def test_stale_thumb_decode_is_dropped(qapp, tmp_path):
    """Rev 6: a thumb job in flight while the file rotates must not re-cache
    the pre-rotation image once the invalidation bump lands."""
    p = _rect_jpeg(tmp_path / "a.jpg", 200, 100)
    win = MainWindow()
    win.show()
    win.open_directory(tmp_path)
    win._list.wait_for_thumbs(30000)
    QApplication.processEvents()
    ep = win._list._thumb_epoch.get(str(p), 0)
    stale = QImage(200, 100, QImage.Format_RGB888)
    stale.fill(QColor(255, 0, 0))
    win._list.invalidate_thumb(str(p))  # file rotates under the in-flight job
    win._list._on_thumb(str(p), stale, ep)  # its emit arrives after the bump
    # Assert without pumping events: pool completions are queued signals and
    # can only land during a pump, so synchronous asserts are race-free while
    # a pump here would let a background refill overwrite the cache.
    assert str(p) not in win._list._cache, "stale decode re-cached old bytes"
    fresh = QImage(100, 200, QImage.Format_RGB888)
    fresh.fill(QColor(0, 255, 0))
    win._list._on_thumb(str(p), fresh, ep + 1)
    thumb = win._list._cache.get(str(p))
    assert thumb is not None and thumb.height() > thumb.width()
    win.close()


def test_rotate_reloads_preview_and_refreshes_thumb(qapp, tmp_path):
    from shutterbox import rotate as rot_mod

    p = _rect_jpeg(tmp_path / "a.jpg", 200, 100)
    win = MainWindow()
    win.show()
    win.open_directory(tmp_path)
    win._list.wait_for_thumbs(30000)
    win._list.select_row(0)
    assert _wait(lambda: win._path is not None)
    assert _wait(lambda: win._preview.linear_full() is not None)
    assert win._preview.linear_full().shape == (100, 200, 3)
    assert str(p) in win._list._cache
    win._act_rot_right.trigger()
    QApplication.processEvents()
    # the row's cache entry is dropped by the rotation, not kept stale: a
    # thumb present here (the pump may already re-decoded it) must be the
    # new orientation, never the pre-rotation one
    thumb0 = win._list._cache.get(str(p))
    assert thumb0 is None or thumb0.height() > thumb0.width()
    assert rot_mod.current_orientation(p) == 6
    # waitForDone alone can return True before the refill timer re-enqueues
    # the dropped thumb: it blocks the very loop that fires the timer. Wait
    # on the post-condition instead (processEvents drives the pump).
    assert _wait(lambda: str(p) in win._list._cache, 30.0)
    assert win._list.wait_for_thumbs(30000)
    assert _wait(
        lambda: win._preview.linear_full() is not None
        and win._preview.linear_full().shape == (200, 100, 3)
    )
    thumb = win._list._cache.get(str(p))
    assert thumb is not None and thumb.height() > thumb.width()


def test_info_bar_text_and_recompute(qapp, tmp_path):
    win = _window3(qapp, tmp_path)
    assert _wait(lambda: win._lbl_info.text() != "")
    text = win._lbl_info.text()
    assert text.count(" · ") == 6
    assert win._lbl_info.toolTip() == text
    # the gradient fixtures carry no EXIF: every slot but KB is a dash
    assert text.startswith("– · – · – · – · – · ")
    win._nav(1)
    assert _wait(lambda: win._path is not None and win._path.endswith("b.jpg"))
    assert win._lbl_info.text() == text
    # recomputed after a refresh too (decision 24)
    win.open_directory(tmp_path)
    QApplication.processEvents()
    assert win._lbl_info.text() == text


def _icon_histogram(pix, bins: int = 8) -> tuple[int, ...]:
    """Luma histogram of the opaque pixels: the invert fingerprint."""
    img = pix.toImage().convertToFormat(QImage.Format_ARGB32)
    arr = np.frombuffer(img.bits(), np.uint8).reshape(img.height(), img.width(), 4)
    opaque = arr[:, :, 3] > 0
    luma = (
        0.299 * arr[:, :, 0] + 0.587 * arr[:, :, 1] + 0.114 * arr[:, :, 2]
    )[opaque]
    hist, _ = np.histogram(luma, bins=bins, range=(0.0, 256.0))
    return tuple(int(v) for v in hist)


# known-good folder-open histograms from the offscreen rasteriser at 20x20:
# dark strokes in bin 0 on the light palette, bright strokes in bin 7 on dark
HIST_LIGHT = (173, 0, 0, 0, 0, 0, 0, 0)
HIST_DARK = (0, 0, 0, 0, 0, 0, 0, 173)


def test_dark_mode_icons_invert(qapp):
    # one icon, histogram fingerprints only: the glyph strokes follow the
    # palette (dark on light, light on dark)
    saved = qapp.palette()
    light = _icon_histogram(
        icon("folder-open").pixmap(QSize(20, 20), QIcon.Normal, QIcon.Off)
    )
    pal = QPalette()
    for group in (QPalette.ColorGroup.Active, QPalette.ColorGroup.Inactive):
        for role in (
            QPalette.ColorRole.ButtonText,
            QPalette.ColorRole.WindowText,
            QPalette.ColorRole.Text,
        ):
            pal.setColor(group, role, QColor(240, 240, 240))
    try:
        qapp.setPalette(pal)
        icons_refresh()
        darkened = _icon_histogram(
            icon("folder-open").pixmap(QSize(20, 20), QIcon.Normal, QIcon.Off)
        )
    finally:
        qapp.setPalette(saved)
        icons_refresh()
    assert light == HIST_LIGHT
    assert darkened == HIST_DARK
