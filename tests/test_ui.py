"""UI tests (offscreen Qt).

Covers icons non-null + attribution present,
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

from kliktone import exporter, external_editor
from kliktone.icons import available_icons, icon, refresh as icons_refresh
from kliktone.imagelist import SORT_BY_FILENAME_KEY, _STAR_FILLED, sort_by_filename_enabled, ImageList
from kliktone.mainwindow import MainWindow
from kliktone.pipeline import (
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
from kliktone.preview import ZOOM_MAX, ZOOM_MIN, Preview
from kliktone.sidecar import load as load_sidecar
from kliktone.sidecar import sidecar_path
from kliktone.sidecar import save as save_sidecar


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
            _GRAD_DIR = Path(tempfile.mkdtemp(prefix="kliktone-grad-"))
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
    p = Path(__file__).resolve().parents[1] / "kliktone" / "icons" / "ATTRIBUTION"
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


# -- star badge -------------------------------------------------------------------
def test_star_badge_click_hits_the_painted_star(qapp, tmp_path):
    """Regression: the badge hit region must cover the star as painted.

    The old rect sat at the row's top-right corner while the star is painted
    into the thumbnail's top-right — so star clicks did nothing and a phantom
    zone at the row edge toggled favorites. This aims at the actual gold
    pixels (mapped widget -> viewport, the space mouse events use) and
    asserts behavior, not any style-specific position.
    """
    from PySide6.QtGui import QMouseEvent

    _gradient_jpeg(tmp_path / "a.jpg", 64, 64)
    _gradient_jpeg(tmp_path / "b.jpg", 64, 64)
    save_sidecar(tmp_path / "a.jpg", Edits(), favorite=True)
    lst = ImageList()
    lst.resize(400, 300)
    lst.show()
    assert lst.open_directory(tmp_path) == 2
    assert lst.wait_for_thumbs()
    assert _wait(lambda: lst.visualItemRect(lst.item(0)).isValid()), "rows never laid out"

    # visualItemRect is viewport coords; the grab is widget coords
    r = lst.visualItemRect(lst.item(0))
    row0 = QRect(lst.viewport().mapTo(lst, r.topLeft()), lst.viewport().mapTo(lst, r.bottomRight()))
    img = lst.grab().toImage()
    target = (_STAR_FILLED.red(), _STAR_FILLED.green(), _STAR_FILLED.blue())
    gold = [
        (x, y)
        for y in range(row0.top(), row0.bottom() + 1)
        for x in range(img.width())
        if (img.pixelColor(x, y).red(), img.pixelColor(x, y).green(), img.pixelColor(x, y).blue()) == target
    ]
    assert gold, "no gold star painted for the favorite row"
    star = QPoint(
        sum(x for x, _ in gold) // len(gold),
        sum(y for _, y in gold) // len(gold),
    )

    hits: list[str] = []
    lst.favorite_clicked.connect(hits.append)

    def press(widget_pos):
        # the view receives mouse events in viewport coordinates
        local = lst.viewport().mapFrom(lst, widget_pos)
        lst.mousePressEvent(
            QMouseEvent(
                QEvent.MouseButtonPress,
                QPointF(local.x(), local.y()),
                QPointF(local.x(), local.y()),
                Qt.LeftButton,
                Qt.LeftButton,
                Qt.NoModifier,
            )
        )

    # clicking the painted star toggles that photo's favorite...
    before = lst.currentRow()
    press(star)
    assert hits == [str(tmp_path / "a.jpg")], "star click did not toggle the favorite"
    assert lst.currentRow() == before, "badge click must not move the selection"

    # ...the old phantom zone (row's top-right corner) must not toggle...
    press(QPoint(row0.right() - 8, row0.top() + 8))
    assert len(hits) == 1, "row corner must not be a favorite zone"
    assert lst.currentRow() == 0, "the corner click selects the row instead"

    # ...and neither does a thumbnail click away from the badge
    press(QPoint(star.x() - 30, star.y()))
    assert len(hits) == 1, "thumbnail click away from the badge must not toggle"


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
    # the preview render is async: wait for the pixmap (and a laid-out
    # viewport) instead of racing _window3's select_row
    assert _wait(lambda: not prev.display_pixmap().isNull() and vp.width() > 0), \
        "preview never rendered"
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


# -- menus, shortcuts, navigation, zoom controls, sort, refresh ------------------
EXPECTED_SHORTCUTS = {
    "_act_open": ["Ctrl+O"],
    "_act_export": ["Ctrl+E"],
    "_act_export_sel": ["Ctrl+Shift+E"],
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
NO_SHORTCUT = {"_act_about", "_act_reveal", "_act_theme_light", "_act_theme_dark", "_act_theme_system",
               "_act_open_external", "_act_choose_editor", "_act_reset_editor"}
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
    # the preview render is async: callers reading display_pixmap() or
    # linear_full() would race the decode job (the documented render-wait
    # race, whose victims rotated among _window3's users)
    assert _wait(lambda: not win._preview.display_pixmap().isNull()), \
        "preview pixmap never rendered"
    return win


def _delete_until_landed(win, src: Path, attempts: int = 8) -> None:
    """Trigger delete, retrying while the trash move is blocked.

    Windows refuses to move a file another process holds open - an
    antivirus or indexer scan handle on a file the suite just wrote, for
    instance (the WinError 32 family the thumb-settle waits address). The
    app then reports "delete failed" and keeps the current image, which is
    correct behavior but not what the delete tests pin; retry until the
    move lands so their assertions test the app, not the environment's
    file locks. Gating on the source file - not on ``_path`` - matters: a
    landed move settles the successor asynchronously at worst, while a
    blocked one must be retried against the same, still-selected source.
    """
    for _ in range(attempts):
        win._act_delete.trigger()
        if not src.exists():
            return
        time.sleep(0.25)
    raise AssertionError(
        f"delete never landed: {src.name} still exists after {attempts} "
        "attempts (transient OS lock?)"
    )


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


def _reset_recent_dirs():
    QSettings().remove("ui/recent_dirs")
    QSettings().sync()


def test_recent_dirs_menu_is_empty_until_shown(qapp, tmp_path):
    # A fresh window's Open Recent submenu must stay empty until it is
    # shown, so menu enumeration never trips over these dynamic actions.
    _reset_recent_dirs()
    win = MainWindow()
    win.open_directory(tmp_path)  # records the folder, leaves the menu empty
    assert win._recent_menu.actions() == []
    win._recent_menu.aboutToShow.emit()  # showing it populates from storage
    assert str(tmp_path) in [a.text() for a in win._recent_menu.actions()]
    _reset_recent_dirs()


def test_recent_dirs_order_dedup_and_open(qapp, tmp_path):
    _reset_recent_dirs()
    win = MainWindow()
    dirA = tmp_path / "A"
    dirB = tmp_path / "B"
    dirA.mkdir()
    dirB.mkdir()
    win.open_directory(dirA)
    win.open_directory(dirB)
    win.open_directory(dirA)  # re-open A: moves to the front, no duplicate
    assert win._load_recent_dirs() == [str(dirA), str(dirB)]

    win._rebuild_recent_menu()
    acts = win._recent_menu.actions()
    # Menu entries show the entire folder path.
    labels = [a.text() for a in acts]
    assert str(dirA) in labels and str(dirB) in labels and "Clear List" in labels
    # the folder that is currently open is checked
    assert [a.text() for a in acts if a.isCheckable() and a.isChecked()] == [str(dirA)]
    # choosing B from the menu opens folder B
    for a in acts:
        if a.text() == str(dirB):
            a.trigger()
            break
    assert str(win._scan_dir) == str(dirB)
    _reset_recent_dirs()


def test_clear_recent_dirs(qapp, tmp_path):
    _reset_recent_dirs()
    win = MainWindow()
    win.open_directory(tmp_path)
    assert win._load_recent_dirs()
    win._clear_recent_dirs()
    assert win._load_recent_dirs() == []
    win._rebuild_recent_menu()
    assert [a.text() for a in win._recent_menu.actions()] == ["(no recent folders)"]
    _reset_recent_dirs()


def test_open_folder_starts_at_home_when_nothing_open(qapp, monkeypatch):
    # nothing open -> the picker opens at the home dir, not the process CWD
    from PySide6.QtWidgets import QFileDialog

    captured: dict = {}

    def fake_getdir(parent, title, directory=""):
        captured["start"] = directory
        return ""  # user cancels

    monkeypatch.setattr(QFileDialog, "getExistingDirectory", fake_getdir)
    win = MainWindow()
    win._on_open_folder()
    assert captured["start"] == str(Path.home())


def test_open_folder_starts_at_current_dir(qapp, tmp_path, monkeypatch):
    # a folder is open -> the picker starts there, however it was opened
    from PySide6.QtWidgets import QFileDialog

    captured: dict = {}

    def fake_getdir(parent, title, directory=""):
        captured["start"] = directory
        return ""  # user cancels

    monkeypatch.setattr(QFileDialog, "getExistingDirectory", fake_getdir)
    win = MainWindow()
    win._scan_dir = tmp_path  # the folder currently open
    win._on_open_folder()
    assert captured["start"] == str(tmp_path)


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
    # Alt+Up steps +10 and Alt+Down steps -10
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


@pytest.mark.skipif(
    not exporter.exiftool_available(), reason="exiftool not installed"
)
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


@pytest.mark.skipif(
    not exporter.exiftool_available(), reason="exiftool not installed"
)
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
    from kliktone import histogram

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


def test_histogram_overlay_is_fixed_during_scroll(qapp, tmp_path):
    """The histogram overlay shows/hides with the toggle and stays pinned to
    the viewport corner while the scene scrolls beneath it.

    It used to be painted from the view's paintEvent into the viewport's
    backing store, so panning a zoomed view smeared and double-exposed it.
    It is now a child widget stacked over the viewport: enabling shows that
    widget, disabling hides it, and scrolling the scene must leave it fixed.
    """
    prev, _src = _loaded_preview(qapp, tmp_path, 500, 400)
    prev.resize(400, 300)
    prev.set_zoom_100()  # image now larger than the view -> scrollbars appear
    QApplication.processEvents()

    assert not prev._hist_overlay.isVisible(), "histogram starts hidden"
    prev.set_histogram(True)
    QApplication.processEvents()
    assert prev._hist_overlay.isVisible(), "enabling must show the overlay"

    pos_before = prev._hist_overlay.pos()
    prev.horizontalScrollBar().setValue(40)
    prev.verticalScrollBar().setValue(30)
    QApplication.processEvents()
    assert prev._hist_overlay.isVisible(), "overlay survives scrolling"
    assert prev._hist_overlay.pos() == pos_before, \
        "overlay must stay pinned, not scroll with the image"

    prev.set_histogram(False)
    QApplication.processEvents()
    assert not prev._hist_overlay.isVisible(), "disabling must hide the overlay"


def test_clear_hides_histogram_overlay(qapp, tmp_path):
    """clear() must not leave a stale histogram over the emptied preview."""
    prev, _src = _loaded_preview(qapp, tmp_path, 500, 400)
    prev.set_histogram(True)
    QApplication.processEvents()
    assert prev._hist_overlay.isVisible(), "precondition: overlay shown"
    prev.clear()
    QApplication.processEvents()
    assert not prev._hist_overlay.isVisible(), "clear must hide the stale histogram"


def test_sidecar_favorite_round_trip(tmp_path):
    from kliktone.sidecar import load as load_edits_only
    from kliktone.sidecar import load_full, save as save_sc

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
    from kliktone import icons as icons_mod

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


def test_paste_edits_keeps_favorites_consistent(qapp, tmp_path):
    # Regression: batch edit operations read the favorite from the sidecar
    # for stack-less targets but from the list's in-memory set for targets
    # with a stack, so an externally changed star was honored for one target
    # and clobbered for another in the same batch. The list's set is the
    # single source: every target keeps the set's value. Paste exercises
    # _apply_edits_to_targets with mixed stack/no-stack targets.
    from kliktone.sidecar import load_full

    win = _window3(qapp, tmp_path)
    b, c = tmp_path / "b.jpg", tmp_path / "c.jpg"
    win._list.select_row(0)  # current: a
    win._act_copy.trigger()
    win._list.item(1).setSelected(True)  # selected {a, b}
    win._act_paste.trigger()  # b gets a stack; c stays stack-less
    assert str(b) in win._stacks and str(c) not in win._stacks

    # an external tool stars both sidecars; the list's set does not know
    for p in (b, c):
        edits, _fav, _warn = load_full(p)
        save_sidecar(p, edits, True)
    assert load_full(b)[1] is True and load_full(c)[1] is True

    win._list.select_row(0)  # current: a; selected {a, b, c}
    win._list.item(1).setSelected(True)
    win._list.item(2).setSelected(True)
    win._act_paste.trigger()  # targets [a, b, c]: a, b have stacks, c does not

    assert load_full(b)[1] is False
    assert load_full(c)[1] is False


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
    from kliktone.pipeline import protect_curve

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
    from kliktone.sidecar import save as save_sc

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


@pytest.mark.skipif(
    not exporter.exiftool_available(), reason="exiftool not installed"
)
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


@pytest.mark.skipif(
    not exporter.exiftool_available(), reason="exiftool not installed"
)
def test_export_all_scope_snapshots_at_click(qapp, tmp_path, monkeypatch):
    from kliktone import exporter as exporter_mod
    from kliktone.exportdialog import ExportDialog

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


def test_nav_anchors_to_displayed_image_not_current_row(qapp, tmp_path):
    # Reproduce the Ctrl+click multi-select mismatch: the viewer keeps the
    # first-selected image (a) on screen, but the list's current row is the
    # last-clicked one (c). Right/Left must navigate from what is on screen,
    # not from currentRow() -- otherwise the first arrow jumps somewhere
    # unexpected.
    win = _window3(qapp, tmp_path)  # displayed a, currentRow 0, selection {a}
    win._list.item(2).setSelected(True)           # Ctrl+click c: selection {a, c}
    win._list.setCurrentItem(win._list.item(2))   # c becomes the current row
    QApplication.processEvents()
    assert win._path.endswith("a.jpg"), "displayed stays the first-selected a"
    assert win._list.currentRow() == 2, "current row is the last-clicked c"
    win._nav(1)  # next after the displayed a, not a wrap from currentRow 2
    assert win._path.endswith("b.jpg")


def test_delete_selects_successor_without_wrap(qapp, tmp_path):
    win = _window3(qapp, tmp_path)
    trash = tmp_path / "trash"
    win._trash_root = trash
    win._list.select_row(0)
    assert _wait(lambda: win._path is not None)
    # settle the thumb loader first: Windows refuses to trash a file an
    # open handle holds (the WinError 32 family behind test_refresh's race)
    win._list.wait_for_thumbs(30000)
    QApplication.processEvents()
    _delete_until_landed(win, tmp_path / "a.jpg")
    # poll the whole post-condition: path and label can settle via queued
    # emissions (thumb/key jobs), so assert only once both agree
    assert _wait(
        lambda: win._path is not None
        and win._path.endswith("b.jpg")
        and win._lbl_num.text() == "1/2"
    )
    # deleting the last row stays at the removal point (no wrap to the first)
    win._list.select_row(1)
    assert _wait(lambda: win._path.endswith("c.jpg"))
    win._list.wait_for_thumbs(30000)
    QApplication.processEvents()
    _delete_until_landed(win, tmp_path / "c.jpg")
    assert _wait(
        lambda: win._path is not None
        and win._path.endswith("b.jpg")
        and win._lbl_num.text() == "1/1"
    )


def test_delete_opens_successor_once(qapp, tmp_path):
    # _selection_changed opens the successor when the selection signal
    # fires; the explicit open in _after_removal covers the case where the
    # signal does not fire and must not double-open when it does
    win = _window3(qapp, tmp_path)
    win._trash_root = tmp_path / "trash"
    win._list.select_row(0)
    assert _wait(lambda: win._path is not None)
    win._list.wait_for_thumbs(30000)
    QApplication.processEvents()
    calls = []
    real_open = win.open_image

    def spy(path):
        calls.append(path)
        real_open(path)

    win.open_image = spy
    _delete_until_landed(win, tmp_path / "a.jpg")
    assert _wait(lambda: win._path is not None and win._path.endswith("b.jpg"))
    QApplication.processEvents()
    assert len(calls) == 1 and calls[0].endswith("b.jpg")


def test_open_empty_directory_clears_state(qapp, tmp_path):
    # opening an empty folder must drop the previous image's preview, edits
    # and enabled state; otherwise edit actions keep acting on a file the
    # empty folder no longer contains
    filled = tmp_path / "filled"
    filled.mkdir()
    _gradient_jpeg(filled / "a.jpg")
    (tmp_path / "empty").mkdir()
    win = MainWindow()
    win.show()
    win.open_directory(filled)
    assert _wait(lambda: win._path is not None)
    win._list.wait_for_thumbs(30000)
    QApplication.processEvents()
    assert _wait(lambda: not win._preview.display_pixmap().isNull()), \
        "preview pixmap never rendered"
    before = (filled / "a.jpg").read_bytes()

    win.open_directory(tmp_path / "empty")

    assert win._path is None
    assert win._preview.display_pixmap().isNull()
    assert not win._act_reset.isEnabled()
    assert not win._act_export.isEnabled()
    # rotate is a no-op without a current image: the old file is untouched
    win._act_rot_right.trigger()
    assert (filled / "a.jpg").read_bytes() == before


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
    from kliktone.preview import _pixmap_from_uint8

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


# The fixture writes EXIF capture times with exiftool, and the expected
# capture-time reshuffle can never land without the binary.
@pytest.mark.skipif(
    not exporter.exiftool_available(), reason="exiftool not installed"
)
def test_sort_capture_time_default_and_toggle(qapp, tmp_path):
    _write_capture_jpeg(tmp_path / "b.jpg", "2020:01:01 10:00:00")
    _write_capture_jpeg(tmp_path / "a.jpg", "2021:01:01 10:00:00")
    _write_capture_jpeg(tmp_path / "c.jpg", "2021:01:01 10:00:00")  # tie on time
    lst = ImageList()
    assert lst.open_directory(tmp_path) == 3
    # capture-time keys arrive on a worker; the list shows filename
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


@pytest.mark.skipif(
    not exporter.exiftool_available(), reason="exiftool not installed"
)
def test_sort_batch_matches_per_file_and_falls_back(qapp, tmp_path, monkeypatch):
    from kliktone import exporter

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
    # settle the rescan's background readers (key-fetch / thumb decode):
    # Windows refuses to unlink a file a reader still holds (WinError 32)
    win._list.wait_for_thumbs(30000)
    QApplication.processEvents()
    for _ in range(100):
        try:
            (tmp_path / "b.jpg").unlink()  # gone on the next rescan
            break
        except PermissionError:
            QApplication.processEvents()
            time.sleep(0.05)
    else:
        pytest.fail("b.jpg stayed locked by a background reader for 5 s")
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
    """An edit whose thumb was LRU-evicted still recomposes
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
            from kliktone.sidecar import load as load_sidecar_dbg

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
    mutate_and_expect("reset", win._act_reset.trigger, False)
    mutate_and_expect("auto_wb", win._act_auto_wb.trigger, True)
    win.close()


def test_stale_thumb_decode_is_dropped(qapp, tmp_path):
    """A thumb job in flight while the file rotates must not re-cache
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


@pytest.mark.skipif(
    not exporter.exiftool_available(), reason="exiftool not installed"
)
def test_rotate_reloads_preview_and_refreshes_thumb(qapp, tmp_path):
    from kliktone import rotate as rot_mod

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
    # recomputed after a refresh too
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


# -- external editor ----------------------------------------------------------------
def _reset_external_editor():
    QSettings().remove(external_editor.EDITOR_KEY)
    QSettings().sync()


def _single_image_window(qapp, tmp_path):
    _gradient_jpeg(tmp_path / "a.jpg")
    win = MainWindow()
    win.show()
    win.open_directory(tmp_path)
    assert _wait(lambda: win._path is not None)
    assert _wait(lambda: not win._preview.display_pixmap().isNull()), \
        "preview pixmap never rendered"
    return win


def test_external_editor_actions_and_reset_state(qapp, tmp_path):
    _reset_external_editor()
    win = MainWindow()
    menus = _menu_actions(win)
    assert win._act_open_external in menus
    assert win._act_choose_editor in menus
    assert win._act_reset_editor in menus
    # nothing configured yet: reset is inert
    assert not win._act_reset_editor.isEnabled()
    editor = tmp_path / "myeditor"
    editor.write_text("")
    external_editor.save_editor(editor)
    win._update_editor_actions()
    assert win._act_reset_editor.isEnabled()
    _reset_external_editor()


def test_choose_external_editor_dialog(qapp, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QFileDialog

    _reset_external_editor()
    editor = tmp_path / "myeditor"
    editor.write_text("")
    editor.chmod(0o755)
    monkeypatch.setattr(
        QFileDialog, "getOpenFileName", staticmethod(lambda *a, **k: (str(editor), ""))
    )
    win = MainWindow()
    win._act_choose_editor.trigger()
    assert external_editor.load_editor() == str(editor)
    assert win._act_reset_editor.isEnabled()
    win._act_reset_editor.trigger()
    assert external_editor.saved_editor() is None
    assert not win._act_reset_editor.isEnabled()
    _reset_external_editor()


def test_choose_external_editor_rejects_non_program(qapp, tmp_path, monkeypatch):
    import sys

    if sys.platform == "win32":
        pytest.skip("the executable-bit check is POSIX-only")
    from PySide6.QtWidgets import QFileDialog

    _reset_external_editor()
    plain = tmp_path / "notes.txt"
    plain.write_text("not a program")
    monkeypatch.setattr(
        QFileDialog, "getOpenFileName", staticmethod(lambda *a, **k: (str(plain), ""))
    )
    win = MainWindow()
    win._act_choose_editor.trigger()
    assert external_editor.saved_editor() is None
    assert "not an executable" in win.statusBar().currentMessage()
    _reset_external_editor()


def _record_opens(monkeypatch):
    calls = []
    monkeypatch.setattr(
        external_editor,
        "open_with_editor",
        lambda path, *, editor=None, **kw: calls.append((str(path), editor)),
    )
    return calls


def test_open_external_uses_configured_editor(qapp, tmp_path, monkeypatch):
    calls = _record_opens(monkeypatch)
    _reset_external_editor()
    win = _single_image_window(qapp, tmp_path)
    editor = tmp_path / "myeditor"
    editor.write_text("")
    external_editor.save_editor(editor)
    win._act_open_external.trigger()
    assert calls == [(str(tmp_path / "a.jpg"), str(editor))]
    _reset_external_editor()


def test_open_external_stale_editor_falls_back(qapp, tmp_path, monkeypatch):
    calls = _record_opens(monkeypatch)
    _reset_external_editor()
    win = _single_image_window(qapp, tmp_path)
    gone = tmp_path / "gone-editor"  # saved but never created -> stale
    external_editor.save_editor(gone)
    win._act_open_external.trigger()
    # stale path reads as None: the system default takes over ...
    assert calls == [(str(tmp_path / "a.jpg"), None)]
    # ... and the status bar explains the substitution
    assert "system default" in win.statusBar().currentMessage()
    _reset_external_editor()


def test_open_external_without_image(qapp, monkeypatch):
    calls = _record_opens(monkeypatch)
    win = MainWindow()
    win._act_open_external.trigger()
    assert calls == []
    assert "no image" in win.statusBar().currentMessage()


def test_context_menu_open_external(qapp, tmp_path, monkeypatch):
    calls = _record_opens(monkeypatch)
    win = _single_image_window(qapp, tmp_path)
    menu = win._build_list_menu(win._list.item(0))
    acts = [a for a in menu.actions() if a.text() == "Open with external editor"]
    assert len(acts) == 1
    assert acts[0].isEnabled()
    acts[0].trigger()
    assert calls == [(str(tmp_path / "a.jpg"), None)]


def test_reload_on_window_activate(qapp, tmp_path):
    win = _single_image_window(qapp, tmp_path)
    src = Path(win._path)
    assert win._preview.display_pixmap().width() == 200
    # a committed Kliktone edit must survive an external rewrite
    win._act_ev_plus.trigger()
    ev = win._edits.exposure_ev
    assert ev != 0.0
    # an external editor saves a different image over the file
    Image.new("RGB", (64, 32), (255, 0, 0)).save(src, quality=95)
    win.changeEvent(QEvent(QEvent.Type.WindowActivate))
    # the reload is async (preview re-decodes): wait for the new dimensions
    assert _wait(lambda: win._preview.display_pixmap().width() == 64), \
        "external change never reloaded"
    assert win._edits.exposure_ev == ev


def test_reload_on_activation_change(qapp, tmp_path, monkeypatch):
    # some platforms report activation only as ActivationChange, never
    # WindowActivate; stub isActiveWindow() so the test does not depend on
    # the platform's activation reporting
    win = _single_image_window(qapp, tmp_path)
    monkeypatch.setattr(win, "isActiveWindow", lambda: True)
    src = Path(win._path)
    Image.new("RGB", (64, 32), (255, 0, 0)).save(src, quality=95)
    win.changeEvent(QEvent(QEvent.Type.ActivationChange))
    assert _wait(lambda: win._preview.display_pixmap().width() == 64), \
        "external change never reloaded"


def test_reload_retries_when_file_changes_during_load(qapp, tmp_path, monkeypatch):
    # An external editor may still be mid-write when activation stamps the
    # file. Simulate the write completing during the load: the recorded
    # stamp must track the final file, not the mid-write snapshot.
    win = _single_image_window(qapp, tmp_path)
    src = Path(win._path)
    Image.new("RGB", (64, 32), (255, 0, 0)).save(src, quality=95)
    from kliktone.sidecar import load_full as real_load_full

    wrote = []

    def load_then_write(path):
        result = real_load_full(path)
        if not wrote:  # the editor finishes saving while we are loading
            wrote.append(True)
            Image.new("RGB", (32, 16), (0, 255, 0)).save(src, quality=95)
        return result

    monkeypatch.setattr("kliktone.mainwindow.load_full", load_then_write)
    win.changeEvent(QEvent(QEvent.Type.WindowActivate))
    assert win._file_stamp == win._stamp_of(src)
    assert _wait(lambda: win._preview.display_pixmap().width() == 32), \
        "final contents never reloaded"


def test_no_reload_when_file_unchanged(qapp, tmp_path):
    win = _single_image_window(qapp, tmp_path)
    win.changeEvent(QEvent(QEvent.Type.WindowActivate))
    # a reload clears the preview synchronously inside changeEvent (the
    # re-render is async), so an untouched file must leave the pixmap intact
    assert not win._preview.display_pixmap().isNull()


def test_activation_change_when_inactive_is_ignored(qapp, tmp_path, monkeypatch):
    # ActivationChange fires on deactivation too; the isActiveWindow() guard
    # must keep those from reloading. Offscreen's activation reporting is
    # not dependable, so stub the platform query (mirrors the test above).
    win = _single_image_window(qapp, tmp_path)
    monkeypatch.setattr(win, "isActiveWindow", lambda: False)
    src = Path(win._path)
    Image.new("RGB", (64, 32), (255, 0, 0)).save(src, quality=95)
    win.changeEvent(QEvent(QEvent.Type.ActivationChange))
    # a reload would clear the preview synchronously; the guard kept it,
    # so the untouched pixmap is still there
    assert not win._preview.display_pixmap().isNull()


def test_activate_with_missing_file_is_noop(qapp, tmp_path):
    win = _single_image_window(qapp, tmp_path)
    Path(win._path).unlink()
    win.changeEvent(QEvent(QEvent.Type.WindowActivate))  # must not raise
    assert not win._preview.display_pixmap().isNull()
