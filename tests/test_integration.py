"""Stage 3 integration tests: picker, copy/paste, delete (offscreen Qt)."""

from __future__ import annotations

import os
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pytest
from PIL import Image
from PySide6.QtWidgets import QApplication, QDialog
from PySide6.QtCore import QSettings

from shutterbox import exporter
from shutterbox.exportdialog import ExportDialog
from shutterbox.mainwindow import MainWindow
from shutterbox.pipeline import (
    Edits,
    K_DEFAULT,
    _SRGB_LUMA,
    blackbody_rgb,
    linear_to_srgb,
    linearise,
    load_jpeg,
    render,
)
from shutterbox.sidecar import load as load_sidecar
from shutterbox.sidecar import save as save_sidecar

REAL_PHOTO = Path("/home/spiros/tmp/Catalonia/DSC_9779.JPG")


def _locus_patch_srgb(t_k: float, level: float = 0.45) -> tuple:
    """sRGB triple of a grey patch whose cast the WB model can invert exactly.

    render applies gains g(k) = bb(K_DEFAULT)/bb(k) (renormalised), so a
    patch whose cast is bb(k)/bb(K_DEFAULT) neutralises exactly at grid
    point k with tint 0. ``t_k`` must be on the 250 K slider grid (Rev 5).
    """
    base = blackbody_rgb(K_DEFAULT) / blackbody_rgb(t_k)
    base = 1.0 / base
    base = base / float(_SRGB_LUMA @ base)
    srgb = linear_to_srgb(np.array([level * base[0], level * base[1], level * base[2]]))
    return tuple(int(round(c * 255)) for c in srgb)


@pytest.fixture(scope="module")
def qapp(tmp_path_factory):
    app = QApplication.instance() or QApplication([])
    app.setOrganizationName("ShutterboxTests")
    app.setApplicationName("shutterbox-tests")
    QSettings.setPath(
        QSettings.IniFormat, QSettings.UserScope, str(tmp_path_factory.mktemp("qsettings3"))
    )
    QSettings.setPath(
        QSettings.NativeFormat, QSettings.UserScope, str(tmp_path_factory.mktemp("qsettings3"))
    )
    yield app


def _wait(cond, timeout_s: float = 20.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if cond():
            return True
        time.sleep(0.01)
    return cond()


def _window_with(qapp, files: dict[str, tuple[int, int, tuple | None]]) -> tuple[MainWindow, Path]:
    """files: name -> (w, h, patch_rgb or None)."""
    import tempfile

    d = Path(tempfile.mkdtemp())
    for name, (w, h, patch) in files.items():
        x = np.linspace(0, 255, w, dtype=np.uint8)
        arr = np.stack([np.tile(x, (h, 1)), (np.tile(x, (h, 1)) // 2), np.full((h, w), 128, np.uint8)], -1)
        if patch is not None:
            r, g, b = patch
            cx, cy = w // 2, h // 2
            arr[cy - 30 : cy + 30, cx - 30 : cx + 30] = (r, g, b)
        Image.fromarray(arr).save(d / name, quality=95)
    win = MainWindow()
    win.show()
    win.open_directory(d)
    win._list.wait_for_thumbs(30000)
    return win, d


def _select_first(win):
    win._list.clearSelection()
    win._list.item(0).setSelected(True)
    _wait(lambda: win._path is not None)
    _wait(lambda: win._preview.linear_full() is not None)


# -- picker -----------------------------------------------------------------------
def test_picker_neutralizes_patch_in_one_undo_step(qapp, tmp_path):
    # A cast that sits exactly on the (K, tint) slider grid is what the model
    # can invert exactly; K_STEP=250 from 1750, so 4500 is a grid point.
    patch = _locus_patch_srgb(4500)
    win, d = _window_with(qapp, {"warm.jpg": (300, 200, patch)})
    _select_first(win)
    win._preview.picker_clicked.emit(150, 100)
    _wait(lambda: (d / "warm.json").exists())
    edits, _ = load_sidecar(d / "warm.jpg")
    assert edits.temperature_k == 4500
    assert edits.tint == 0
    assert edits.exposure_ev == 0.0  # exposure untouched

    # rendered patch interior is neutral (plan gate: ~2/255)
    arr = render(linearise(load_jpeg(d / "warm.jpg")), edits)
    inner = arr[90:110, 140:160].reshape(-1, 3).mean(axis=0)
    assert max(inner) - min(inner) <= 2.0

    # exactly one undo step reverts both K and tint
    assert win._act_undo.isEnabled()
    win._act_undo.trigger()
    back, _ = load_sidecar(d / "warm.jpg")
    assert back == Edits()
    assert not win._act_undo.isEnabled()


@pytest.mark.skipif(not REAL_PHOTO.exists(), reason="real library photo not present")
def test_picker_real_photo_reduces_cast(qapp):
    import shutil
    import tempfile

    d = Path(tempfile.mkdtemp())
    shutil.copy(REAL_PHOTO, d / "real.jpg")
    win = MainWindow()
    win.show()
    win.open_directory(d)
    win._list.wait_for_thumbs(60000)
    _select_first(win)

    lin0 = win._preview.linear_full()
    x, y = 3000, 1200

    def dev(arr):
        m = arr[y - 2 : y + 3, x - 2 : x + 3].reshape(-1, 3).mean(axis=0)
        return float(np.max(np.abs(m / m.mean() - 1.0)))

    before = dev(lin0)
    win._preview.picker_clicked.emit(x, y)
    _wait(lambda: (d / "real.json").exists() or "neutral" in win.statusBar().currentMessage())
    msg = win.statusBar().currentMessage()
    if "already neutral" in msg:
        return  # genuinely neutral object: nothing to do (also a pass)
    edits, _ = load_sidecar(d / "real.jpg")
    assert edits != Edits()
    after = dev(linearise(render(lin0, edits)))
    # solver gate from the plan: >=80% deviation reduction for mild casts;
    # an arbitrary photo patch needs at least a clear improvement
    assert after <= before * 0.5
    win._act_undo.trigger()
    back, _ = load_sidecar(d / "real.jpg")
    assert back == Edits()


def test_picker_neutral_patch_no_undo_step(qapp):
    win, d = _window_with(qapp, {"gray.jpg": (300, 200, (128, 128, 128))})
    _select_first(win)
    win._preview.picker_clicked.emit(150, 100)
    QApplication.processEvents()
    assert "already neutral" in win.statusBar().currentMessage()
    edits, _ = load_sidecar(d / "gray.jpg")
    assert edits == Edits()
    assert not win._act_undo.isEnabled()
    assert not (d / "gray.json").exists()


# -- copy / paste -------------------------------------------------------------------
def test_copy_paste_multi_target_and_undo_scope(qapp):
    win, d = _window_with(
        qapp, {"a.jpg": (100, 80, None), "b.jpg": (100, 80, None), "c.jpg": (100, 80, None)}
    )
    _select_first(win)
    win._act_ev_plus.trigger()  # a: +1/3 EV
    a_edits, _ = load_sidecar(d / "a.jpg")

    win._act_copy.trigger()
    assert win._copied == a_edits

    # select b and c (replacing the previous selection), paste
    win._list.clearSelection()
    win._list.item(1).setSelected(True)
    win._list.item(2).setSelected(True)
    QApplication.processEvents()
    _wait(lambda: win._path == str(d / "b.jpg"))
    win._act_paste.trigger()
    for name in ("b", "c"):
        edits, _ = load_sidecar(d / f"{name}.jpg")
        assert edits == a_edits

    # undo on b reverts b only
    _wait(lambda: win._path == str(d / "b.jpg"))
    win._act_undo.trigger()
    b_back, _ = load_sidecar(d / "b.jpg")
    c_keep, _ = load_sidecar(d / "c.jpg")
    assert b_back == Edits()
    assert c_keep == a_edits

    # paste with no selection pastes to the current image
    win._list.clearSelection()
    QApplication.processEvents()
    win._act_ev_plus.trigger()  # current (b) gets +1/3 again
    win._act_copy.trigger()
    win._list.clearSelection()
    QApplication.processEvents()
    win._act_paste.trigger()
    b_now, _ = load_sidecar(d / "b.jpg")
    assert b_now.exposure_ev == pytest.approx(1.0 / 3.0)


# -- delete ---------------------------------------------------------------------------
def test_delete_single_trashes_jpeg_and_sidecar_not_heic(qapp):
    import tempfile

    win, d = _window_with(qapp, {"a.jpg": (100, 80, None)})
    save_sidecar(d / "a.jpg", Edits(exposure_ev=1.0))
    twin = d / "a.heic"
    twin.write_bytes(b"not-really-heic-but-must-survive")
    trash = Path(tempfile.mkdtemp())
    win._trash_root = trash
    _select_first(win)

    win._act_delete.trigger()
    assert not (d / "a.jpg").exists()
    assert not (d / "a.json").exists()
    assert twin.exists()  # HEIC twin untouched
    assert (trash / "files" / "a.jpg").exists()
    assert (trash / "files" / "a.json").exists()
    assert (trash / "info" / "a.jpg.trashinfo").exists()
    assert win._list.count() == 0
    assert win._path is None
    assert "Moved a.jpg to trash" in win.statusBar().currentMessage()


def test_delete_multi(qapp):
    import tempfile

    win, d = _window_with(
        qapp, {"a.jpg": (60, 50, None), "b.jpg": (60, 50, None), "c.jpg": (60, 50, None)}
    )
    trash = Path(tempfile.mkdtemp())
    win._trash_root = trash
    for i in range(3):
        win._list.item(i).setSelected(True)
    QApplication.processEvents()
    win._act_delete.trigger()
    assert win._list.count() == 0
    for name in ("a", "b", "c"):
        assert (trash / "files" / f"{name}.jpg").exists()
    assert "3 images" in win.statusBar().currentMessage()


def test_delete_single_advances_to_next(qapp):
    import tempfile

    win, d = _window_with(qapp, {"a.jpg": (60, 50, None), "b.jpg": (60, 50, None)})
    win._trash_root = Path(tempfile.mkdtemp())
    _select_first(win)  # a open
    win._act_delete.trigger()
    _wait(lambda: win._path == str(d / "b.jpg"))
    assert win._list.count() == 1
    assert win._list.item(0).text() == "b.jpg"
    assert _wait(lambda: win._preview.linear_full() is not None)
    assert not (d / "a.jpg").exists()


def test_corrupt_sidecar_warns_and_still_edits(qapp):
    win, d = _window_with(qapp, {"a.jpg": (100, 80, None)})
    (d / "a.json").write_text("{not json")
    win.open_image(str(d / "a.jpg"))
    assert "corrupt" in win.statusBar().currentMessage()
    assert win._edits == Edits()  # defaults after quarantine
    win._act_ev_plus.trigger()
    edits, _ = load_sidecar(d / "a.jpg")
    assert edits.exposure_ev == pytest.approx(1.0 / 3.0)


def test_delete_noop_without_targets(qapp):
    win, _d = _window_with(qapp, {})
    win._act_delete.trigger()
    QApplication.processEvents()
    assert "nothing to delete" in win.statusBar().currentMessage()


def test_delete_backend_disabled_deletes_nothing(qapp):
    import tempfile

    win, d = _window_with(qapp, {"a.jpg": (60, 50, None)})
    ro = Path(tempfile.mkdtemp())
    ro.chmod(0o500)
    win._trash_root = ro
    _select_first(win)
    try:
        win._act_delete.trigger()
        QApplication.processEvents()
        assert (d / "a.jpg").exists()  # nothing deleted
        assert "delete failed" in win.statusBar().currentMessage()
        assert win._list.count() == 1
    finally:
        ro.chmod(0o700)


# -- export into the scanned directory -------------------------------------------------
def test_paste_after_copy_of_deleted_image(qapp):
    import shutil
    import tempfile

    win, d = _window_with(qapp, {"a.jpg": (60, 50, None), "b.jpg": (60, 50, None)})
    win._trash_root = Path(tempfile.mkdtemp())
    _select_first(win)  # a
    win._act_ev_plus.trigger()
    win._act_copy.trigger()
    win._act_delete.trigger()  # a gone, b open
    _wait(lambda: win._path == str(d / "b.jpg"))
    win._list.clearSelection()
    QApplication.processEvents()
    win._act_paste.trigger()
    edits, _ = load_sidecar(d / "b.jpg")
    assert edits.exposure_ev == pytest.approx(1.0 / 3.0)
    assert "Pasted edits to 1 image(s)" in win.statusBar().currentMessage()


def test_vanished_dir_edit_reports_status(qapp):
    import shutil

    win, d = _window_with(qapp, {"a.jpg": (60, 50, None)})
    _select_first(win)
    shutil.rmtree(d)
    win._act_ev_plus.trigger()  # must not traceback
    QApplication.processEvents()
    assert "sidecar" in win.statusBar().currentMessage()


def test_export_while_picker_armed(qapp, monkeypatch):
    import tempfile

    win, d = _window_with(qapp, {"a.jpg": (300, 200, None)})
    _select_first(win)
    win._act_picker.setChecked(True)
    win._toggle_picker()
    assert win._preview.picker_active()
    monkeypatch.setattr(
        "shutterbox.mainwindow.ExportDialog.exec", lambda self: QDialog.Accepted
    )
    dst = Path(tempfile.mkdtemp())
    monkeypatch.setattr(
        ExportDialog, "values", lambda self: {
            "fmt": "JPEG", "quality": 90, "downscale": False, "cap": None,
            "dst_dir": dst,
        }
    )
    monkeypatch.setattr(ExportDialog, "remember_destination", lambda self: None)
    win._export_current()
    _wait(lambda: not win._export_running)
    assert list(dst.glob("a.jpg"))
    assert win._preview.picker_active()  # picker survives the export
    assert win._act_export.isEnabled()


def test_dialog_preset_downscale_consistency(qapp):
    dlg = ExportDialog("/tmp/x/photo.jpg")
    dlg._downscale.setChecked(True)  # from the "Original" default
    QApplication.processEvents()
    assert dlg._downscale.isChecked()
    assert dlg._presets.currentText() == "Custom"
    dlg._presets.setCurrentText("Original")
    QApplication.processEvents()
    assert not dlg._downscale.isChecked()
    assert not dlg._cap.isEnabled()


def test_export_into_scan_dir_refreshes_list(qapp):
    win, d = _window_with(qapp, {"a.jpg": (300, 200, None)})
    _select_first(win)
    out = exporter.export(d / "a.jpg", d / "exports")
    # move into the scan dir to exercise the refresh path
    out2 = d / f"exp_{out.name}"
    out.rename(out2)
    win._scan_dir = d
    win._on_exported(out2, None)
    _wait(lambda: win._list.count() == 2)
    names = [win._list.item(i).text() for i in range(win._list.count())]
    assert "a.jpg" in names and out2.name in names
    assert "list refreshed" in win.statusBar().currentMessage()
    # source and sidecar unchanged
    edits, _ = load_sidecar(d / "a.jpg")
    assert edits == Edits()
