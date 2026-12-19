"""Windows Recycle Bin trash backend: real shell round trip + send2trash wiring.

The round-trip test leaves one tiny probe file in the user's Recycle Bin —
that is the honest cost of proving the file is restorable there instead of
permanently deleted; emptying the bin is not on the table. Under a sandboxed
or locked-down execution context the bin is not writable, the shell then
permanently deletes the file (exactly what Explorer does in the same
situation), and the round trip skips instead of failing — the write probe
below tells "bin not writable here" (skip) apart from "bin writable but the
file vanished" (fail).
"""

from __future__ import annotations

import sys
import uuid
from pathlib import Path

import pytest

from shutterbox import trash


pytestmark = pytest.mark.skipif(
    sys.platform != "win32", reason="Recycle Bin backend is Windows-only"
)


@pytest.fixture
def src(tmp_path):
    p = tmp_path / "probe.jpg"
    p.write_bytes(b"\xff\xd8\xff\xe0" + uuid.uuid4().bytes + b"0" * 32)
    return p


def _sid_dirs(bin_root: Path) -> list[Path]:
    """Readable per-user Recycle Bin dirs; empty when the bin is unreadable."""
    try:
        return [d for d in bin_root.iterdir() if d.is_dir()]
    except OSError:
        return []


def test_recycle_bin_round_trip(src):
    """A trashed file leaves disk and is restorable from the Recycle Bin."""
    payload = src.read_bytes()

    assert trash.trash_file(src) is None  # auto backend -> send2trash
    assert not src.exists()

    # The shell stores the bytes under <drive>:\$Recycle.Bin\<sid>\$R… until
    # the bin is emptied; finding them there is what separates a real Recycle
    # Bin move from a silent permanent delete.
    bin_root = Path(src.anchor + "$Recycle.Bin")
    if not bin_root.is_dir():
        pytest.skip("no Recycle Bin on this drive")
    found = []
    for sid_dir in _sid_dirs(bin_root):
        try:
            for p in sid_dir.glob("$R*"):
                if p.is_file() and p.stat().st_size == len(payload):
                    if p.read_bytes() == payload:
                        found.append(p)
        except OSError:  # other users' bins are not readable
            continue
    if found:
        return  # real Recycle Bin move confirmed

    # Not found: either the bin is not writable in this execution context
    # (sandboxed/locked-down — the shell permanently deletes, matching
    # Explorer) or it is writable and the move silently failed. Probe
    # writability to tell them apart; the probe file is removed again.
    writable = False
    for sid_dir in _sid_dirs(bin_root):
        probe = sid_dir / "shutterbox-writable-probe.tmp"
        try:
            probe.write_bytes(b"")
            writable = True
        except OSError:
            continue
        finally:
            try:
                probe.unlink()
            except OSError:
                pass
        if writable:
            break
    if not writable:
        pytest.skip(
            "Recycle Bin not writable in this execution context (sandboxed or "
            "locked-down); the shell permanently deletes, matching Explorer"
        )
    pytest.fail(
        "Recycle Bin is writable but the trashed file was not found in it — "
        "the drive's Recycle Bin may be disabled or the send2trash call broke"
    )


def test_auto_backend_routes_through_send2trash(monkeypatch, src):
    """The Windows auto backend hands the file path to send2trash."""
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