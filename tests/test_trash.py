"""Trash backend selection: gio first, manual fallback, root pinning."""

import subprocess

import pytest

from shutterbox import trash


@pytest.fixture
def src(tmp_path):
    p = tmp_path / "a.jpg"
    p.write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 32)
    return p


def test_auto_prefers_gio(src, monkeypatch):
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(
        trash.shutil, "which", lambda n: "/usr/bin/gio" if n == "gio" else None
    )
    monkeypatch.setattr(trash.subprocess, "run", fake_run)
    assert trash.trash_file(src) is None
    assert seen["cmd"] == ["/usr/bin/gio", "trash", str(src)]
    assert src.exists()  # the fake gio does not move anything


def test_auto_falls_back_to_manual_when_gio_refuses(src, tmp_path, monkeypatch):
    root = tmp_path / "trash"
    monkeypatch.setattr(trash, "default_trash_root", lambda: root)
    monkeypatch.setattr(
        trash.shutil, "which", lambda n: "/usr/bin/gio" if n == "gio" else None
    )

    def fake_run(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 1, b"", b"refused")

    monkeypatch.setattr(trash.subprocess, "run", fake_run)
    dest = trash.trash_file(src)
    assert dest == root / "files" / "a.jpg"
    assert (root / "info" / "a.jpg.trashinfo").exists()
    assert not src.exists()


def test_auto_without_gio_uses_manual(src, tmp_path, monkeypatch):
    root = tmp_path / "trash"
    monkeypatch.setattr(trash, "default_trash_root", lambda: root)
    monkeypatch.setattr(trash.shutil, "which", lambda n: None)
    assert trash.trash_file(src) == root / "files" / "a.jpg"


def test_gio_backend_raises_when_gio_missing(src, monkeypatch):
    monkeypatch.setattr(trash.shutil, "which", lambda n: None)
    with pytest.raises(trash.TrashError):
        trash.trash_file(src, backend="gio")


def test_gio_backend_raises_on_refusal(src, monkeypatch):
    monkeypatch.setattr(trash.shutil, "which", lambda n: "/usr/bin/gio")

    def fake_run(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 1, b"", b"nope")

    monkeypatch.setattr(trash.subprocess, "run", fake_run)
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