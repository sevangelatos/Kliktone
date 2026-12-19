"""Trash backend selection: gio first, manual fallback, root pinning."""

import subprocess
import sys

import pytest

from shutterbox import trash


@pytest.fixture
def src(tmp_path):
    p = tmp_path / "a.jpg"
    p.write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 32)
    return p


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Windows auto backend is the Recycle Bin (test_trash_windows.py)",
)
def test_auto_backend_selection(src, tmp_path, monkeypatch):
    root = tmp_path / "trash"
    monkeypatch.setattr(trash, "default_trash_root", lambda: root)
    # gio present and happy: gio wins
    seen = {}

    def fake_run_ok(cmd, **kw):
        seen["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(
        trash.shutil, "which", lambda n: "/usr/bin/gio" if n == "gio" else None
    )
    monkeypatch.setattr(trash.subprocess, "run", fake_run_ok)
    assert trash.trash_file(src) is None
    assert seen["cmd"] == ["/usr/bin/gio", "trash", str(src)]
    assert src.exists()  # the fake gio does not move anything
    # gio refuses: manual fallback

    def fake_run_refuses(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 1, b"", b"refused")

    monkeypatch.setattr(trash.subprocess, "run", fake_run_refuses)
    dest = trash.trash_file(src)
    assert dest == root / "files" / "a.jpg"
    assert (root / "info" / "a.jpg.trashinfo").exists()
    assert not src.exists()
    # no gio at all: manual again, on a fresh file
    second = tmp_path / "b.jpg"
    second.write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 32)
    monkeypatch.setattr(trash.shutil, "which", lambda n: None)
    assert trash.trash_file(second) == root / "files" / "b.jpg"


def test_gio_backend_raises_when_unusable(src, monkeypatch):
    monkeypatch.setattr(trash.shutil, "which", lambda n: None)
    with pytest.raises(trash.TrashError):
        trash.trash_file(src, backend="gio")
    monkeypatch.setattr(trash.shutil, "which", lambda n: "/usr/bin/gio")
    monkeypatch.setattr(
        trash.subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, b"", b"nope"),
    )
    with pytest.raises(trash.TrashError):
        trash.trash_file(src, backend="gio")


def test_trash_root_pins_manual(src, tmp_path):
    root = tmp_path / "pinned"
    dest = trash.trash_file(src, root)
    assert dest == root / "files" / "a.jpg"
    assert (root / "info" / "a.jpg.trashinfo").exists()


def test_missing_file_raises(src):
    src.unlink()
    with pytest.raises(trash.TrashError):
        trash.trash_file(src)


def test_unknown_backend_raises(src):
    with pytest.raises(ValueError):
        trash.trash_file(src, backend="gio-2")
