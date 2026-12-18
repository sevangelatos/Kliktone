"""Reveal-in-file-manager: command resolution, spawn behaviour, UI wiring."""

import subprocess
from pathlib import Path

import numpy as np
import pytest
from PIL import Image
from PySide6.QtCore import Qt

from shutterbox import filemgr
from shutterbox.mainwindow import MainWindow

ALL = {
    "nautilus",
    "dolphin",
    "nemo",
    "caja",
    "thunar",
    "pcmanfm",
    "pcmanfm-qt",
    "io.elementary.files",
    "dde-file-manager",
    "peony",
    "cosmic-files",
    "xdg-open",
}


def _which(names):
    def lookup(name):
        return f"/usr/bin/{name}" if name in names else None

    return lookup


def _np(s):
    """Path exactly as command_for normalizes it on this host.

    The Linux command paths run through pathlib, so a POSIX-style literal
    turns into backslashes on Windows; comparing against the normalized form
    keeps these tests host-neutral.
    """
    return str(Path(s))


# -- command resolution -------------------------------------------------------------


def test_command_for_per_manager_flag_styles():
    p = "/lib/img.jpg"
    norm = _np(p)
    parent = _np("/lib")
    # select-flag managers
    assert filemgr.command_for(
        p, desktop="GNOME", which=_which({"nautilus"}), platform="linux"
    ) == ["nautilus", "--select", norm]
    assert filemgr.command_for(
        p, desktop="KDE", which=_which({"dolphin"}), platform="linux"
    ) == ["dolphin", "--select", norm]
    assert filemgr.command_for(
        p, desktop="MATE", which=_which({"caja"}), platform="linux"
    ) == ["caja", "--select", norm]
    # bare-select managers take the path
    assert filemgr.command_for(
        p, desktop="Cinnamon", which=_which({"nemo"}), platform="linux"
    ) == ["nemo", norm]
    assert filemgr.command_for(
        p, desktop="Elementary", which=_which({"io.elementary.files"}), platform="linux"
    ) == ["io.elementary.files", norm]
    # folder-only managers get the parent
    assert filemgr.command_for(
        p, desktop="XFCE", which=_which({"thunar"}), platform="linux"
    ) == ["thunar", parent]
    assert filemgr.command_for(
        p, desktop="LXQt", which=_which({"pcmanfm-qt"}), platform="linux"
    ) == ["pcmanfm-qt", parent]


def test_command_resolution_order():
    # desktop preference beats the fallback order
    got = filemgr.command_for(
        "/lib/i.jpg", desktop="ubuntu:GNOME", which=_which(ALL), platform="linux"
    )
    assert got == ["nautilus", "--select", _np("/lib/i.jpg")]
    # Cinnamon reports itself as X-Cinnamon; the x- prefix must not hide it
    # from the preference table
    got = filemgr.command_for(
        "/lib/i.jpg",
        desktop="X-Cinnamon",
        which=_which({"nautilus", "nemo"}),
        platform="linux",
    )
    assert got == ["nemo", _np("/lib/i.jpg")]
    # unknown desktop: fallback order, skipping missing managers
    got = filemgr.command_for(
        "/lib/i.jpg", desktop="WeirdDE", which=_which(ALL), platform="linux"
    )
    assert got == ["nautilus", "--select", _np("/lib/i.jpg")]
    got = filemgr.command_for(
        "/lib/i.jpg", desktop="", which=_which(ALL - {"nautilus"}), platform="linux"
    )
    assert got == ["dolphin", "--select", _np("/lib/i.jpg")]
    # last resort and absence
    assert filemgr.command_for(
        "/lib/img.jpg", desktop="", which=_which({"xdg-open"}), platform="linux"
    ) == ["xdg-open", _np("/lib")]
    assert (
        filemgr.command_for(
            "/lib/img.jpg", desktop="", which=_which(set()), platform="linux"
        )
        is None
    )


# -- windows ------------------------------------------------------------------------


def test_command_for_windows_selects_via_explorer():
    # Explorer needs the path glued to /select, and quoted as a whole, so the
    # command is a single command-line string rather than an argv list
    p = r"C:\Users\me\My Pictures\img.jpg"
    assert filemgr.command_for(p, platform="win32") == f'explorer /select,"{_np(p)}"'


def test_reveal_windows_spawns_explorer(monkeypatch):
    seen = {}

    def fake_popen(cmd, **kw):
        seen["cmd"] = cmd
        seen["kw"] = kw
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    p = r"C:\Users\me\My Pictures\img.jpg"
    filemgr.reveal(p, platform="win32")
    assert seen["cmd"] == f'explorer /select,"{_np(p)}"'
    assert seen["kw"]["stdout"] is subprocess.DEVNULL
    assert seen["kw"]["start_new_session"] is True


# -- spawning ------------------------------------------------------------------------


def test_reveal_spawns_detached(monkeypatch):
    seen = {}

    def fake_popen(cmd, **kw):
        seen["cmd"] = cmd
        seen["kw"] = kw
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(filemgr.shutil, "which", _which({"dolphin"}))
    filemgr.reveal("/lib/img.jpg", platform="linux")
    assert seen["cmd"] == ["dolphin", "--select", _np("/lib/img.jpg")]
    assert seen["kw"]["stdout"] is subprocess.DEVNULL
    assert seen["kw"]["start_new_session"] is True


def test_reveal_without_any_manager_raises(monkeypatch):
    monkeypatch.setattr(filemgr.shutil, "which", _which(set()))
    with pytest.raises(filemgr.RevealError):
        filemgr.reveal("/lib/img.jpg", platform="linux")


def test_reveal_spawn_failure_raises(monkeypatch):
    def boom(cmd, **kw):
        raise OSError("nope")

    monkeypatch.setattr(subprocess, "Popen", boom)
    monkeypatch.setattr(filemgr.shutil, "which", _which({"thunar"}))
    with pytest.raises(filemgr.RevealError):
        filemgr.reveal("/lib/img.jpg", platform="linux")


# -- main window wiring ---------------------------------------------------------------


class _Recorder:
    def __init__(self):
        self.paths = []

    def __call__(self, path):
        self.paths.append(path)


@pytest.fixture
def win(qapp, tmp_path):
    from shutterbox.pipeline import Edits
    from shutterbox.sidecar import save as save_sidecar

    arr = np.full((48, 64, 3), 128, np.uint8)
    for i in range(3):
        p = tmp_path / f"img{i}.jpg"
        Image.fromarray(arr).save(p)
        save_sidecar(p, Edits(contrast=i))
    w = MainWindow()
    w.open_directory(tmp_path)
    yield w
    w.close()


def test_menu_action_reveals_current_image(win, monkeypatch):
    rec = _Recorder()
    monkeypatch.setattr(filemgr, "reveal", rec)
    path = win._list.item(1).data(Qt.UserRole)
    win.open_image(path)
    win._act_reveal.trigger()
    assert rec.paths == [path]


def test_menu_action_without_current_image_reports(qapp, tmp_path, monkeypatch):
    w = MainWindow()
    monkeypatch.setattr(filemgr, "reveal", _Recorder())
    w._act_reveal.trigger()
    assert "no image" in w.statusBar().currentMessage()
    w.close()


def test_reveal_failure_reports_in_status(win, monkeypatch):
    def boom(path):
        raise filemgr.RevealError("no file manager found")

    monkeypatch.setattr(filemgr, "reveal", boom)
    win.open_image(win._list.item(0).data(Qt.UserRole))
    win._act_reveal.trigger()
    assert "no file manager" in win.statusBar().currentMessage()


def test_context_menu_reveals_the_clicked_row(win, monkeypatch):
    rec = _Recorder()
    monkeypatch.setattr(filemgr, "reveal", rec)
    row = win._list.item(1)
    menu = win._build_list_menu(row)
    act = next(a for a in menu.actions() if a.text() == "Show in file manager")
    assert act.isEnabled()
    act.trigger()
    assert rec.paths == [row.data(Qt.UserRole)]