"""Reveal-in-file-manager: command resolution, spawn behaviour, UI wiring."""

import subprocess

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


# -- command resolution -------------------------------------------------------------


def test_select_flag_managers_get_the_flag():
    p = "/lib/img.jpg"
    assert filemgr.command_for(p, desktop="GNOME", which=_which({"nautilus"})) == [
        "nautilus",
        "--select",
        p,
    ]
    assert filemgr.command_for(p, desktop="KDE", which=_which({"dolphin"})) == [
        "dolphin",
        "--select",
        p,
    ]
    assert filemgr.command_for(p, desktop="MATE", which=_which({"caja"})) == [
        "caja",
        "--select",
        p,
    ]


def test_bare_select_managers_take_the_path():
    p = "/lib/img.jpg"
    assert filemgr.command_for(p, desktop="Cinnamon", which=_which({"nemo"})) == [
        "nemo",
        p,
    ]
    assert filemgr.command_for(
        p, desktop="Elementary", which=_which({"io.elementary.files"})
    ) == ["io.elementary.files", p]


def test_folder_only_managers_get_the_parent():
    p = "/lib/img.jpg"
    assert filemgr.command_for(p, desktop="XFCE", which=_which({"thunar"})) == [
        "thunar",
        "/lib",
    ]
    assert filemgr.command_for(p, desktop="LXQt", which=_which({"pcmanfm-qt"})) == [
        "pcmanfm-qt",
        "/lib",
    ]


def test_desktop_preference_beats_fallback_order():
    # GNOME session with both nautilus and dolphin installed: nautilus wins
    got = filemgr.command_for("/lib/i.jpg", desktop="ubuntu:GNOME", which=_which(ALL))
    assert got == ["nautilus", "--select", "/lib/i.jpg"]
    # Cinnamon reports itself as X-Cinnamon; the x- prefix must not hide it
    # from the preference table
    got = filemgr.command_for(
        "/lib/i.jpg", desktop="X-Cinnamon", which=_which({"nautilus", "nemo"})
    )
    assert got == ["nemo", "/lib/i.jpg"]


def test_fallback_order_when_desktop_unknown():
    got = filemgr.command_for("/lib/i.jpg", desktop="WeirdDE", which=_which(ALL))
    assert got == ["nautilus", "--select", "/lib/i.jpg"]
    # first missing manager is skipped, next installed one is used
    got = filemgr.command_for(
        "/lib/i.jpg", desktop="", which=_which(ALL - {"nautilus"})
    )
    assert got == ["dolphin", "--select", "/lib/i.jpg"]


def test_xdg_open_fallback_opens_the_folder():
    got = filemgr.command_for("/lib/img.jpg", desktop="", which=_which({"xdg-open"}))
    assert got == ["xdg-open", "/lib"]


def test_nothing_installed_returns_none():
    assert filemgr.command_for("/lib/img.jpg", desktop="", which=_which(set())) is None


# -- spawning ------------------------------------------------------------------------


def test_reveal_spawns_detached(monkeypatch):
    seen = {}

    def fake_popen(cmd, **kw):
        seen["cmd"] = cmd
        seen["kw"] = kw
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(filemgr.shutil, "which", _which({"dolphin"}))
    filemgr.reveal("/lib/img.jpg")
    assert seen["cmd"] == ["dolphin", "--select", "/lib/img.jpg"]
    assert seen["kw"]["stdout"] is subprocess.DEVNULL
    assert seen["kw"]["start_new_session"] is True


def test_reveal_without_any_manager_raises(monkeypatch):
    monkeypatch.setattr(filemgr.shutil, "which", _which(set()))
    with pytest.raises(filemgr.RevealError):
        filemgr.reveal("/lib/img.jpg")


def test_reveal_spawn_failure_raises(monkeypatch):
    def boom(cmd, **kw):
        raise OSError("nope")

    monkeypatch.setattr(subprocess, "Popen", boom)
    monkeypatch.setattr(filemgr.shutil, "which", _which({"thunar"}))
    with pytest.raises(filemgr.RevealError):
        filemgr.reveal("/lib/img.jpg")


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