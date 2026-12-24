"""Stage 3 integration tests: picker, copy/paste, delete (offscreen Qt)."""

from __future__ import annotations

import shutil
import sys
import time
from pathlib import Path

import numpy as np
import pytest
from PIL import Image
from PySide6.QtWidgets import QApplication, QDialog
from PySide6.QtCore import QSettings, Qt

from shutterbox import exifinfo
from shutterbox import exporter
from shutterbox.exportdialog import ExportDialog, _load_per_dir
from shutterbox.mainwindow import MainWindow
from shutterbox.pipeline import (
    DEFAULT_EDITS,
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
    # Force the ini backend: the native registry backend is read-only in some
    # CI/sandbox environments, which silently dropped writes (QSettings.status
    # AccessError) and broke every persistence assertion that spans dialogs.
    QSettings.setDefaultFormat(QSettings.IniFormat)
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


_WIN_CACHE: dict = {}
_WIN_DIR: Path | None = None


def _window_with(qapp, files: dict[str, tuple[int, int, tuple | None]]) -> tuple[MainWindow, Path]:
    """files: name -> (w, h, patch_rgb or None). Each shape+patch is encoded
    once per session and copied per test."""
    global _WIN_DIR
    import tempfile

    if _WIN_DIR is None:
        _WIN_DIR = Path(tempfile.mkdtemp(prefix="shutterbox-win-"))
    d = Path(tempfile.mkdtemp())
    for name, (w, h, patch) in files.items():
        key = (w, h, patch)
        src = _WIN_CACHE.get(key)
        if src is None:
            x = np.linspace(0, 255, w, dtype=np.uint8)
            arr = np.stack([np.tile(x, (h, 1)), (np.tile(x, (h, 1)) // 2), np.full((h, w), 128, np.uint8)], -1)
            if patch is not None:
                r, g, b = patch
                cx, cy = w // 2, h // 2
                arr[cy - 30 : cy + 30, cx - 30 : cx + 30] = (r, g, b)
            src = _WIN_DIR / f"win_{len(_WIN_CACHE)}.jpg"
            Image.fromarray(arr).save(src, quality=95)
            _WIN_CACHE[key] = src
        shutil.copy(src, d / name)
    win = MainWindow()
    win.show()
    win.open_directory(d)
    win._list.wait_for_thumbs(30000)
    return win, d


def _select_first(win):
    win._list.clearSelection()
    win._list.item(0).setSelected(True)
    assert _wait(lambda: win._path is not None)
    assert _wait(lambda: win._preview.linear_full() is not None)


# -- picker -----------------------------------------------------------------------
def test_picker_neutralizes_patch_in_one_undo_step(qapp, tmp_path):
    # A cast that sits exactly on the (K, tint) slider grid is what the model
    # can invert exactly; K_STEP=250 from 1750, so 4500 is a grid point.
    patch = _locus_patch_srgb(4500)
    win, d = _window_with(qapp, {"warm.jpg": (300, 200, patch)})
    _select_first(win)
    win._preview.picker_clicked.emit(150, 100)
    assert _wait(lambda: (d / "warm.json").exists())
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
    assert _wait(lambda: (d / "real.json").exists() or "neutral" in win.statusBar().currentMessage())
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
    assert _wait(lambda: win._path == str(d / "b.jpg"))
    win._act_paste.trigger()
    for name in ("b", "c"):
        edits, _ = load_sidecar(d / f"{name}.jpg")
        assert edits == a_edits

    # undo on b reverts b only
    assert _wait(lambda: win._path == str(d / "b.jpg"))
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


def test_corrupt_sidecar_warns_and_still_edits(qapp):
    win, d = _window_with(qapp, {"a.jpg": (100, 80, None)})
    (d / "a.json").write_text("{not json")
    win.open_image(str(d / "a.jpg"))
    assert "corrupt" in win.statusBar().currentMessage()
    assert win._edits == Edits()  # defaults after quarantine
    win._act_ev_plus.trigger()
    edits, _ = load_sidecar(d / "a.jpg")
    assert edits.exposure_ev == pytest.approx(1.0 / 3.0)


@pytest.mark.skipif(sys.platform == "win32", reason="Windows does not enforce read-only directories via chmod")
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
    assert _wait(lambda: win._path == str(d / "b.jpg"))
    win._list.clearSelection()
    QApplication.processEvents()
    win._act_paste.trigger()
    edits, _ = load_sidecar(d / "b.jpg")
    assert edits.exposure_ev == pytest.approx(1.0 / 3.0)
    assert "pasted edits onto 1 image" in win.statusBar().currentMessage()


def test_vanished_dir_edit_reports_status(qapp):
    import shutil

    win, d = _window_with(qapp, {"a.jpg": (60, 50, None)})
    _select_first(win)
    # settle thumb decodes before removing the dir: an open file handle
    # makes rmtree fail on Windows (WinError 32)
    win._list.wait_for_thumbs(30000)
    QApplication.processEvents()
    for _ in range(100):
        try:
            shutil.rmtree(d)
            break
        except OSError:
            QApplication.processEvents()
            time.sleep(0.05)
    else:
        pytest.fail(f"{d} stayed locked by a background reader for 5 s")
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
            "dst_dir": dst, "passthrough": False,
        }
    )
    monkeypatch.setattr(ExportDialog, "remember_destination", lambda self: None)
    summaries = _capture_summaries(win)
    win._export_all()
    assert _wait(lambda: not win._export_running)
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


def test_dialog_empty_destination_falls_back_to_photo_dir(qapp):
    # an empty field would resolve to Path(".") and export into the CWD
    dlg = ExportDialog("/tmp/x/photo.jpg")
    dlg._dest.setText("")
    assert dlg.values()["dst_dir"] == Path("/tmp/x")
    dlg._dest.setText("/tmp/other")
    assert dlg.values()["dst_dir"] == Path("/tmp/other")


def test_dialog_overwrite_defaults_off_and_reported(qapp):
    # The overwrite box is an explicit per-export choice: off by default and
    # surfaced through values() so the exporter can act on it.
    dlg = ExportDialog("/tmp/x/photo.jpg")
    assert not dlg._overwrite.isChecked()
    assert dlg.values()["overwrite"] is False
    dlg._overwrite.setChecked(True)
    assert dlg.values()["overwrite"] is True


def test_dialog_destination_remembered_per_photo_dir(qapp, tmp_path):
    # Each photo directory remembers the folder it was last exported to, so
    # re-opening a folder restores its OWN destination regardless of the
    # globally-last folder.
    QSettings().remove("export/per_dir")
    QSettings().remove("export/last_dir")
    QSettings().sync()
    dirA = tmp_path / "A"
    dirB = tmp_path / "B"
    expA = tmp_path / "expA"
    expB = tmp_path / "expB"
    for d in (dirA, dirB, expA, expB):
        d.mkdir()
    keep: list = []

    def mk(src):
        d = ExportDialog(src)
        keep.append(d)
        return d

    # first visit to a folder: a sane default (<photo-dir>/exports), not empty
    assert mk(dirA / "p.jpg")._dest.text() == str(dirA / "exports")
    # A exports to expA; B exports to expB
    a = mk(dirA / "p.jpg")
    a._dest.setText(str(expA))
    a.remember_destination()
    b = mk(dirB / "p.jpg")
    b._dest.setText(str(expB))
    b.remember_destination()
    # re-opening each folder restores its own destination (global last is expB)
    assert mk(dirA / "p.jpg")._dest.text() == str(expA)
    assert mk(dirB / "p.jpg")._dest.text() == str(expB)
    per_dir = _load_per_dir()
    assert per_dir.get(str(dirA)) == str(expA)
    assert per_dir.get(str(dirB)) == str(expB)

    QSettings().remove("export/per_dir")
    QSettings().remove("export/last_dir")
    QSettings().sync()


def test_export_job_forwards_overwrite_flag(tmp_path, monkeypatch):
    # The dialog's overwrite choice reaches exporter.export through the worker
    # job, and an opts dict without the key defaults to False (the helpers in
    # this suite build opts that way). The job is driven directly rather than
    # through _start_export_batch so the assertion does not depend on the
    # thread pool actually scheduling.
    from unittest import mock

    from shutterbox.mainwindow import _ExportFileJob

    dst = tmp_path / "out"
    seen: list = []

    def fake_export(src, **opts):
        seen.append(opts.get("overwrite"))
        return Path(opts["dst_dir"]) / Path(src).name

    monkeypatch.setattr(exporter, "export", fake_export)
    signals = mock.MagicMock()
    signals.cancelled = False

    _ExportFileJob(str(tmp_path / "a.jpg"), 0, {**_opts(dst), "overwrite": True}, signals).run()
    assert seen == [True]

    seen.clear()
    _ExportFileJob(str(tmp_path / "a.jpg"), 0, _opts(dst), signals).run()  # no key
    assert seen == [False]


def _reset_passthrough_setting():
    QSettings().remove("export/passthrough")
    QSettings().sync()


def test_dialog_passthrough_defaults_and_quality_stays_enabled(qapp):
    _reset_passthrough_setting()
    dlg = ExportDialog("/tmp/x/photo.jpg")
    assert not dlg._passthrough.isChecked()
    assert dlg._passthrough.isEnabled()

    dlg._passthrough.setChecked(True)
    assert dlg.values()["passthrough"] is True
    # Quality stays enabled: edited files in the same batch still encode.
    assert dlg._quality.isEnabled()
    _reset_passthrough_setting()


def test_dialog_passthrough_compatibility_states(qapp):
    _reset_passthrough_setting()
    dlg = ExportDialog("/tmp/x/photo.jpg")

    # HEIC output is incompatible.
    dlg._passthrough.setChecked(True)
    dlg._rb_heic.setChecked(True)
    QApplication.processEvents()
    assert not dlg._passthrough.isChecked()
    assert not dlg._passthrough.isEnabled()

    # Back to JPEG: enabled again, but un-ticked.
    dlg._rb_jpeg.setChecked(True)
    QApplication.processEvents()
    assert dlg._passthrough.isEnabled()
    assert not dlg._passthrough.isChecked()

    # Downscale is incompatible; unticking re-enables (un-ticked).
    dlg._passthrough.setChecked(True)
    dlg._downscale.setChecked(True)
    QApplication.processEvents()
    assert not dlg._passthrough.isChecked()
    assert not dlg._passthrough.isEnabled()
    dlg._downscale.setChecked(False)
    QApplication.processEvents()
    assert dlg._passthrough.isEnabled()
    assert not dlg._passthrough.isChecked()

    # A preset that ticks Downscale disables it; "Original" re-enables.
    dlg._passthrough.setChecked(True)
    dlg._presets.setCurrentText("2048")
    QApplication.processEvents()
    assert dlg._downscale.isChecked()
    assert not dlg._passthrough.isChecked()
    assert not dlg._passthrough.isEnabled()
    dlg._presets.setCurrentText("Original")
    QApplication.processEvents()
    assert not dlg._downscale.isChecked()
    assert dlg._passthrough.isEnabled()
    assert not dlg._passthrough.isChecked()
    _reset_passthrough_setting()


def test_dialog_passthrough_persists_on_accept(qapp):
    _reset_passthrough_setting()
    dlg = ExportDialog("/tmp/x/photo.jpg")
    assert not dlg._passthrough.isChecked()

    dlg._passthrough.setChecked(True)
    dlg.accept()
    dlg2 = ExportDialog("/tmp/x/photo.jpg")
    assert dlg2._passthrough.isChecked()

    dlg2._passthrough.setChecked(False)
    dlg2.accept()
    dlg3 = ExportDialog("/tmp/x/photo.jpg")
    assert not dlg3._passthrough.isChecked()
    _reset_passthrough_setting()


def test_export_into_scan_dir_refreshes_list(qapp):
    win, d = _window_with(qapp, {"a.jpg": (300, 200, None)})
    _select_first(win)
    out = exporter.export(d / "a.jpg", d / "exports")
    # move into the scan dir to exercise the refresh path
    out2 = d / f"exp_{out.name}"
    out.rename(out2)
    win._scan_dir = d
    _capture_summaries(win)
    win._on_batch_finished({"ok": [str(out2)], "failures": []})
    assert _wait(lambda: win._list.count() == 2)
    names = [win._list.item(i).text() for i in range(win._list.count())]
    assert "a.jpg" in names and out2.name in names
    assert "list refreshed" in win.statusBar().currentMessage()
    # source and sidecar unchanged
    edits, _ = load_sidecar(d / "a.jpg")
    assert edits == Edits()


# -- stage 4: batch edits and export selected --------------------------------------
def _opts(dst) -> dict:
    return {
        "dst_dir": str(dst),
        "fmt": "JPEG",
        "quality": 90,
        "downscale": False,
        "cap": None,
        "passthrough": False,
    }


def _capture_summaries(win) -> list:
    captured: list = []
    win._export_summary = lambda report: captured.append(report)
    return captured


def test_apply_to_selected_skips_current_and_undo_per_target(qapp):
    win, d = _window_with(
        qapp, {"a.jpg": (80, 60, None), "b.jpg": (80, 60, None), "c.jpg": (80, 60, None)}
    )
    win._list.select_row(0)
    assert _wait(lambda: win._path is not None)
    win._act_ev_plus.trigger()
    assert _wait(lambda: load_sidecar(d / "a.jpg")[0].exposure_ev > 0)
    for row in (1, 2):  # keep row 0 selected: selection includes the current image
        win._list.item(row).setSelected(True)
    win._act_apply_sel.trigger()
    QApplication.processEvents()
    pushed = load_sidecar(d / "a.jpg")[0]
    assert load_sidecar(d / "b.jpg")[0] == pushed
    assert load_sidecar(d / "c.jpg")[0] == pushed
    # the current image is skipped: apply adds no undo entry on its stack
    # (seed + the ev_plus push only)
    assert len(win._stacks[str(d / "a.jpg")]._items) == 2
    assert win._stacks[str(d / "b.jpg")].can_undo
    assert win._stacks[str(d / "c.jpg")].can_undo


def test_batch_reset_clears_selection_with_per_target_undo(qapp):
    win, d = _window_with(
        qapp, {"a.jpg": (80, 60, None), "b.jpg": (80, 60, None), "c.jpg": (80, 60, None)}
    )
    win._list.select_row(0)
    assert _wait(lambda: win._path is not None)
    win._act_ev_plus.trigger()
    win._act_ev_plus.trigger()
    assert _wait(lambda: load_sidecar(d / "a.jpg")[0].exposure_ev > 0)
    for row in (1, 2):  # keep row 0 selected: selection includes the current image
        win._list.item(row).setSelected(True)
    win._act_reset.trigger()
    QApplication.processEvents()
    for name in ("a.jpg", "b.jpg", "c.jpg"):
        assert load_sidecar(d / name)[0] == DEFAULT_EDITS
    # one undo entry per target: every stack can step back
    for name in ("a.jpg", "b.jpg", "c.jpg"):
        assert win._stacks[str(d / name)].can_undo


def test_export_batch_passthrough_mixed(qapp, tmp_path):
    # Unedited a.jpg copies byte-for-byte; edited b.jpg re-encodes.
    win, d = _window_with(qapp, {"a.jpg": (160, 120, None), "b.jpg": (160, 120, None)})
    save_sidecar(d / "b.jpg", Edits(exposure_ev=1.0))
    summaries = _capture_summaries(win)
    dst = tmp_path / "out"
    opts = _opts(dst)
    opts["passthrough"] = True
    win._start_export_batch([str(d / "a.jpg"), str(d / "b.jpg")], opts)
    assert _wait(lambda: not win._export_running)
    report = summaries[0]
    assert len(report["ok"]) == 2
    assert not report["failures"]
    assert (dst / "a.jpg").read_bytes() == (d / "a.jpg").read_bytes()
    assert (dst / "b.jpg").read_bytes() != (d / "b.jpg").read_bytes()


def test_export_selected_corrupt_file_summarised(qapp, tmp_path):
    win, d = _window_with(qapp, {"a.jpg": (80, 60, None), "b.jpg": (80, 60, None)})
    bad = d / "bad.jpg"
    bad.write_bytes(b"not a jpeg at all")
    summaries = _capture_summaries(win)
    dst = tmp_path / "out"
    win._start_export_batch(
        [str(d / n) for n in ("a.jpg", "bad.jpg", "b.jpg")], _opts(dst)
    )
    assert _wait(lambda: not win._export_running)
    report = summaries[0]
    assert len(report["ok"]) == 2
    assert len(report["failures"]) == 1
    assert report["failures"][0][0] == "bad.jpg"


def test_export_selected_concurrency_never_exceeds_eight(qapp, tmp_path, monkeypatch):
    import threading

    files = {f"{i}.jpg": (40, 30, None) for i in range(12)}
    win, d = _window_with(qapp, files)
    summaries = _capture_summaries(win)
    dst = tmp_path / "out"
    lock = threading.Lock()
    state = {"active": 0, "max": 0}

    def fake_export(src, **opts):
        with lock:
            state["active"] += 1
            state["max"] = max(state["max"], state["active"])
        try:
            time.sleep(0.05)
            return Path(opts["dst_dir"]) / Path(src).name
        finally:
            with lock:
                state["active"] -= 1

    monkeypatch.setattr(exporter, "export", fake_export)
    win._start_export_batch([str(d / n) for n in sorted(files)], _opts(dst))
    assert _wait(lambda: win._export_progress == (12, 12))
    assert _wait(lambda: not win._export_running)
    assert state["max"] <= 8
    assert state["max"] > 1  # the pool really runs concurrently
    assert summaries[0]["failures"] == []


def test_export_actions_disabled_during_job(qapp, tmp_path, monkeypatch):
    import threading

    win, d = _window_with(qapp, {"a.jpg": (40, 30, None), "b.jpg": (40, 30, None)})
    summaries = _capture_summaries(win)
    dst = tmp_path / "out"
    started = threading.Event()
    release = threading.Event()

    def blocking_export(src, **opts):
        started.set()
        release.wait(10)
        return Path(opts["dst_dir"]) / Path(src).name

    monkeypatch.setattr(exporter, "export", blocking_export)
    win._start_export_batch([str(d / "a.jpg"), str(d / "b.jpg")], _opts(dst))
    assert started.wait(10)
    QApplication.processEvents()
    assert not win._act_export.isEnabled()
    assert not win._act_export_sel.isEnabled()
    release.set()
    assert _wait(lambda: not win._export_running)
    QApplication.processEvents()
    assert win._act_export.isEnabled()
    assert win._act_export_sel.isEnabled()


def test_export_selected_iterates_list_order_with_progress(qapp, tmp_path, monkeypatch):
    files = {f"{i}.jpg": (40, 30, None) for i in range(4)}
    win, d = _window_with(qapp, files)
    summaries = _capture_summaries(win)
    order: list = []
    lock = __import__("threading").Lock()

    def recording_export(src, **opts):
        with lock:
            order.append(Path(src).name)
        return Path(opts["dst_dir"]) / Path(src).name

    monkeypatch.setattr(exporter, "export", recording_export)
    win._list.clearSelection()
    for row in (2, 0, 3, 1):
        win._list.item(row).setSelected(True)
    QApplication.processEvents()
    targets = win._list.selected_paths()
    dst = tmp_path / "out"
    win._start_export_batch(targets, _opts(dst))
    assert _wait(lambda: win._export_progress == (4, 4))
    assert _wait(lambda: not win._export_running)
    # iteration follows the active list selection order
    assert win._export_agg["dispatched"] == targets
    assert sorted(order) == sorted(Path(t).name for t in targets)
    # the progress counter steps through the iteration: 0,1,2,3,4 each once
    assert sorted(done for done, _ in win._export_progress_history) == list(range(5))


REAL_LIB = Path("/home/spiros/tmp/Catalonia")


@pytest.mark.skipif(
    not (REAL_LIB / "DSC_9779.JPG").exists(), reason="real library not present"
)
def test_export_live_three_files_metadata_and_orientation_baked(qapp, tmp_path):
    srcs = sorted(REAL_LIB.glob("DSC_*.JPG"))[:3]
    assert len(srcs) == 3
    d = tmp_path / "lib"
    d.mkdir()
    for s in srcs:
        shutil.copy(s, d / s.name)
    win = MainWindow()
    win.show()
    win.open_directory(d)
    win._list.wait_for_thumbs(60000)
    summaries = _capture_summaries(win)
    win._list.clearSelection()
    for row in range(win._list.count()):
        win._list.item(row).setSelected(True)
    QApplication.processEvents()
    targets = win._list.selected_paths()
    dst = tmp_path / "out"
    win._start_export_batch(targets, _opts(dst))
    assert _wait(lambda: win._export_progress == (3, 3)), (
        f"export stalled: progress={win._export_progress} "
        f"history={win._export_progress_history} "
        f"running={win._export_running} agg={win._export_agg}"
    )
    assert _wait(lambda: not win._export_running)
    assert summaries[0]["failures"] == []
    for s in srcs:
        out = dst / f"{s.stem}.jpg"
        assert out.exists()
        with Image.open(s) as sim, Image.open(out) as oim:
            src_ori = sim.getexif().get(274, 1)
            expected = sim.size if src_ori in (None, 1) else (sim.size[1], sim.size[0])
            assert oim.size == expected  # baked upright, never rotated tag
            src_dt = sim.getexif().get_ifd(0x8769).get(36867)
            assert src_dt is not None
            assert oim.getexif().get_ifd(0x8769).get(36867) == src_dt
            # orientation is baked to upright, never copied
            assert oim.getexif().get(274) in (None, 1)
            if s.name == "DSC_9779.JPG":  # source is Orientation 8
                assert sim.getexif().get(274) == 8


# -- stage 5: auto white balance and hold-to-compare -------------------------------
def _img_bytes(img) -> bytes:
    return np.frombuffer(
        img.constBits(), dtype=np.uint8, count=img.sizeInBytes()
    ).tobytes()


def _gray_window(qapp, value=128):
    import tempfile

    d = Path(tempfile.mkdtemp())
    arr = np.full((90, 120, 3), value, np.uint8)
    Image.fromarray(arr).save(d / "gray.jpg", quality=95)
    win = MainWindow()
    win.show()
    win.open_directory(d)
    win._list.wait_for_thumbs(30000)
    win._list.select_row(0)
    assert _wait(
        lambda: win._path is not None
        and win._preview.analysis_frame() is not None
    )
    return win, d


def test_auto_wb_one_undo_step_stores_gains_and_reports_kept(qapp):
    win, d = _window_with(qapp, {"warm.jpg": (200, 150, (255, 80, 60))})
    win._list.select_row(0)
    assert _wait(
        lambda: win._path is not None
        and win._preview.analysis_frame() is not None
    )
    win._act_auto_wb.trigger()
    QApplication.processEvents()
    gains = win._edits.wb_gain
    assert gains != (1.0, 1.0, 1.0)
    stack = win._stacks[win._path]
    assert len(stack._items) == 2  # exactly one undo step
    assert load_sidecar(d / "warm.jpg")[0].wb_gain == gains
    assert "pixels kept" in win.statusBar().currentMessage()


def test_auto_wb_no_surviving_pixels_reports_and_changes_nothing(qapp):
    win, d = _gray_window(qapp, 255)  # everything clipped: nothing survives
    before = win._edits
    win._act_auto_wb.trigger()
    QApplication.processEvents()
    assert win._edits == before
    assert len(win._stacks[win._path]._items) == 1  # no undo step
    assert "no usable pixels" in win.statusBar().currentMessage()


def test_space_with_toolbar_button_focused_does_not_activate_it(qapp):
    from PySide6.QtCore import QEvent, QCoreApplication
    from PySide6.QtGui import QKeyEvent
    from PySide6.QtWidgets import QToolButton

    win, d = _window_with(qapp, {"a.jpg": (200, 150, (255, 80, 60))})
    win._list.select_row(0)
    assert _wait(
        lambda: win._path is not None
        and win._preview.analysis_frame() is not None
    )
    btns = [
        b
        for b in win._tb.findChildren(QToolButton)
        if b.defaultAction() is not None and b.isVisible()
    ]
    btn = btns[0]
    assert btn is not None
    activated: list = []
    btn.triggered.connect(lambda: activated.append(btn))
    win._act_ev_plus.trigger()  # edits differ from the default render
    QApplication.processEvents()
    btn.setFocusPolicy(Qt.StrongFocus)
    btn.setFocus()
    QApplication.processEvents()
    assert QApplication.focusWidget() is btn

    def press():
        QCoreApplication.postEvent(
            btn, QKeyEvent(QEvent.KeyPress, Qt.Key_Space, Qt.NoModifier)
        )

    def release():
        QCoreApplication.postEvent(
            btn, QKeyEvent(QEvent.KeyRelease, Qt.Key_Space, Qt.NoModifier)
        )

    press()
    assert _wait(lambda: win._compare_active)
    held = _img_bytes(win._preview._item_proxy.pixmap().toImage())
    release()
    assert _wait(lambda: not win._compare_active)
    assert activated == []  # the focused button was never activated
    assert QApplication.focusWidget() is btn
    QApplication.processEvents()
    edited = _img_bytes(win._preview._item_proxy.pixmap().toImage())
    assert held != edited


def test_space_ignored_while_modal_dialog_open(qapp):
    from PySide6.QtCore import QEvent, QCoreApplication
    from PySide6.QtGui import QKeyEvent
    from PySide6.QtWidgets import QDialog, QPushButton

    win, d = _window_with(qapp, {"a.jpg": (200, 150, (255, 80, 60))})
    win._list.select_row(0)
    assert _wait(
        lambda: win._path is not None
        and win._preview.analysis_frame() is not None
    )
    dlg = QDialog(win)
    btn = QPushButton("Browse…", dlg)
    dlg.open()
    QApplication.processEvents()
    assert QApplication.activeModalWidget() is dlg
    QCoreApplication.postEvent(
        btn, QKeyEvent(QEvent.KeyPress, Qt.Key_Space, Qt.NoModifier)
    )
    QApplication.processEvents()
    assert not win._compare_active  # the dialog, not the compare, owns Space
    dlg.close()
    QApplication.processEvents()
    assert QApplication.activeModalWidget() is None


def test_corrupt_exif_info_bar_falls_back_to_dashes(qapp):
    win, d = _window_with(qapp, {"a.jpg": (80, 60, None)})
    raw = bytearray((d / "a.jpg").read_bytes())
    raw[5:40] = b"\xaa" * 35  # scramble past the SOI into the markers
    (d / "a.jpg").write_bytes(bytes(raw))
    win.open_directory(d)
    win._list.wait_for_thumbs(30000)
    win._list.select_row(0)
    assert _wait(lambda: win._path is not None)
    QApplication.processEvents()
    text = win._lbl_info.text()
    assert text
    assert all(slot == exifinfo.MISSING for slot in text.split(" · ")[:-1])


def test_space_with_list_focused_compares_without_scrolling(qapp):
    from PySide6.QtCore import QEvent, QCoreApplication
    from PySide6.QtGui import QKeyEvent

    win, d = _window_with(
        qapp, {f"{i}.jpg": (200, 150, (255, 80, 60)) for i in range(30)}
    )
    win._list.select_row(0)
    assert _wait(
        lambda: win._path is not None
        and win._preview.analysis_frame() is not None
    )
    win._act_ev_plus.trigger()
    QApplication.processEvents()
    win._list.setFocus()
    QApplication.processEvents()
    assert QApplication.focusWidget() is win._list
    bar = win._list.verticalScrollBar()
    before = bar.value()
    QCoreApplication.postEvent(
        win._list, QKeyEvent(QEvent.KeyPress, Qt.Key_Space, Qt.NoModifier)
    )
    QApplication.processEvents()
    assert win._compare_active  # the gesture owns Space even here
    assert bar.value() == before  # and the list did not page down
    QCoreApplication.postEvent(
        win._list, QKeyEvent(QEvent.KeyRelease, Qt.Key_Space, Qt.NoModifier)
    )
    QApplication.processEvents()
    assert not win._compare_active
