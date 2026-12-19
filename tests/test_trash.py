"""Trash: send2trash for the system trash, manual freedesktop for pinned roots."""

import pytest

from shutterbox import trash


@pytest.fixture
def src(tmp_path):
    p = tmp_path / "a.jpg"
    p.write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 32)
    return p


def test_auto_routes_through_send2trash(monkeypatch, src):
    """Without a trash_root the file is handed to send2trash (system trash)."""
    seen = {}

    def fake_send2trash(paths):
        seen["paths"] = paths

    monkeypatch.setattr(trash, "send2trash", fake_send2trash)
    assert trash.trash_file(src) is None
    assert seen["paths"] == str(src)


def test_send2trash_error_raises_trasherror(monkeypatch, src):
    """A send2trash failure surfaces as TrashError, not a raw OSError."""

    def boom(paths):
        raise OSError(13, "Permission denied", str(src))

    monkeypatch.setattr(trash, "send2trash", boom)
    with pytest.raises(trash.TrashError, match="cannot trash"):
        trash.trash_file(src)


def test_trash_root_pins_manual(src, tmp_path):
    root = tmp_path / "pinned"
    dest = trash.trash_file(src, root)
    assert dest == root / "files" / "a.jpg"
    assert (root / "info" / "a.jpg.trashinfo").exists()


def test_missing_file_raises(src):
    src.unlink()
    with pytest.raises(trash.TrashError):
        trash.trash_file(src)