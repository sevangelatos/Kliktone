"""Stage 2 UI tests (offscreen Qt).

Covers the plan's Stage-2 checks: icons non-null + attribution present,
transformation mode rules (Smooth != 1:1, Fast at 1:1), pixel-exactness at
1:1 with integer pan, fit centring, zoom clamps, and the failure cases
(empty directory, corrupt JPEG skipped with a status message).
"""

from __future__ import annotations

import json
import os
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pytest
from PIL import Image
from PySide6.QtCore import QPoint, QPointF, Qt, QSettings
from PySide6.QtGui import QImage, QPainter
from PySide6.QtWidgets import QApplication

from shutterbox.icons import available_icons, icon
from shutterbox.imagelist import ImageList
from shutterbox.mainwindow import MainWindow
from shutterbox.pipeline import DEFAULT_EDITS, Edits, linearise, load_jpeg, render
from shutterbox.preview import ZOOM_MAX, ZOOM_MIN, Preview
from shutterbox.sidecar import load as load_sidecar
from shutterbox.sidecar import save as save_sidecar


@pytest.fixture(scope="module")
def qapp(tmp_path_factory):
    app = QApplication.instance() or QApplication([])
    app.setOrganizationName("ShutterboxTests")
    app.setApplicationName("shutterbox-tests")
    QSettings.setPath(
        QSettings.IniFormat, QSettings.UserScope, str(tmp_path_factory.mktemp("qsettings"))
    )
    yield app


def _wait(cond, timeout_s: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if cond():
            return True
        time.sleep(0.01)
    return cond()


def _gradient_jpeg(path, w: int = 200, h: int = 100):
    x = np.linspace(0, 255, w, dtype=np.uint8)
    row = np.tile(x, (h, 1))
    arr = np.stack([row, (row // 2).astype(np.uint8), np.full((h, w), 128, np.uint8)], -1)
    Image.fromarray(arr).save(path, quality=95)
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


def test_attribution_present():
    p = __import__("pathlib").Path(__file__).resolve().parents[1] / "shutterbox" / "icons" / "ATTRIBUTION"
    text = p.read_text()
    assert "Tabler" in text and "MIT" in text and "tabler.io/icons" in text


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
    _wait(lambda: lst.count() == 1)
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
    prev, _src = _loaded_preview(qapp, tmp_path)
    vp = prev.viewport()
    img = prev.display_pixmap()
    # fit scale = min(vp.w/pw, vp.h/ph); fit is exempt from the 25% floor
    expected_scale = min(vp.width() / img.width(), vp.height() / img.height())
    assert prev.scale_factor() == pytest.approx(expected_scale, rel=1e-6)
    centre_scene = prev.mapToScene(vp.rect().center())
    # image centre in scene coords is (w/2, h/2) of the displayed pixmap
    assert centre_scene.x() == pytest.approx(img.width() / 2, abs=1.5)
    assert centre_scene.y() == pytest.approx(img.height() / 2, abs=1.5)
    # manual zoom clamps
    prev.zoom_by(100.0)
    assert prev.scale_factor() == pytest.approx(ZOOM_MAX)
    prev.zoom_by(0.001)
    assert prev.scale_factor() == pytest.approx(ZOOM_MIN)
    prev.set_zoom_100()
    assert prev.scale_factor() == pytest.approx(1.0)


def test_transformation_mode_rules(qapp, tmp_path):
    prev, _src = _loaded_preview(qapp, tmp_path)

    def smooth(view):
        return bool(view.renderHints() & QPainter.SmoothPixmapTransform)

    prev.set_zoom_100()
    assert not smooth(prev)  # Fast at 1:1
    prev.zoom_by(ZOOM_MAX)
    assert smooth(prev)  # Smooth at != 1:1
    prev.fit_view()  # scale 4.0 -> Smooth
    assert smooth(prev)


def test_pixel_exact_at_1_to_1(qapp, tmp_path):
    # image larger than the 800x600 viewport so panning is possible
    prev, src = _loaded_preview(qapp, tmp_path, 900, 700)
    prev.set_zoom_100()
    _wait(lambda: prev.full_pixmap() is not None)
    # displayed pixmap must equal the pipeline render exactly
    expected = render(linearise(load_jpeg(src)), Edits())
    shown = prev.display_pixmap().toImage()
    assert shown.width() == 900 and shown.height() == 700
    for (x, y) in [(0, 0), (31, 23), (63, 47), (899, 699)]:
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
    _wait(lambda: win._path is not None)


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
    assert raw["version"] == 1
    assert raw["edits"]["exposure_ev"] == pytest.approx(1.0 / 3.0)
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


def test_picker_maps_to_source_coords_on_big_image(qapp, tmp_path):
    """Proxy tier must not leak: clicks report source pixels, not proxy pixels."""
    from PySide6.QtGui import QMouseEvent
    from PySide6.QtCore import QEvent

    prev, _src = _loaded_preview(qapp, tmp_path, 3000, 2000)
    prev.set_picker(True)
    hits = []
    prev.picker_clicked.connect(lambda x, y: hits.append((x, y)))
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
    assert hits
    x, y = hits[0]
    assert (x, y) == (round(expected.x()), round(expected.y()))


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


def test_full_swap_keeps_view_centre(qapp, tmp_path):
    prev, _src = _loaded_preview(qapp, tmp_path, 3000, 2000)
    prev.set_zoom_100()
    _wait(lambda: prev.display_pixmap().width() == 3000)
    vp = prev.viewport()
    before = prev.mapToScene(vp.rect().center())
    prev.set_edits(Edits(exposure_ev=0.1))  # proxy now; full arrives debounced
    _wait(lambda: prev.display_pixmap().width() == 3000 and prev._item_full.isVisible())
    after = prev.mapToScene(vp.rect().center())
    assert (after - before).manhattanLength() <= 1.0
