"""Trash backends: Recycle Bin via send2trash on Windows, gio/manual freedesktop elsewhere.

Windows: the ``send2trash`` package sends files to the Recycle Bin —
restorable, headless (no dialogs), and oversized files are deleted outright
exactly like Explorer does. Its Windows backend uses ``SHFileOperationW``
with ``FOF_ALLOWUNDO`` (or ``IFileOperation`` when pywin32 is installed) and
converts long paths via ``GetShortPathNameW``, so MAX_PATH is not a limit.
Linux: ``gio trash`` when available (Probe 1 (Rev 5) found it refusing this
filesystem and ``trash-put`` absent, so a manual freedesktop backend was
written; re-probed 2026-12-17, gio 2.72 trashes correctly), with the manual
backend as the fallback for machines without gio. send2trash is not used on
Linux because the manual backend honors an explicit ``trash_root`` (tests,
custom roots), which send2trash cannot target. macOS has no backend yet and
still falls through to the manual freedesktop root, which is wrong there
too; send2trash would fix it with a one-line platform check.

Passing ``trash_root`` pins the manual backend to that root (tests, custom
roots); ``backend="manual"`` forces it otherwise.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from send2trash import send2trash

_FILES = "files"
_INFO = "info"


class TrashError(RuntimeError):
    """Raised when a file cannot be moved to the trash."""


def default_trash_root() -> Path:
    return Path.home() / ".local" / "share" / "Trash"


def _collision(stem: str, suffix: str, files: Path) -> Path:
    dest = files / f"{stem}{suffix}"
    n = 2
    while dest.exists():
        dest = files / f"{stem}-{n}{suffix}"
        n += 1
    return dest


def _gio_trash(src: Path) -> bool:
    """True when gio accepted the file; False when it is missing/refused."""
    gio = shutil.which("gio")
    if gio is None:
        return False
    proc = subprocess.run(
        [gio, "trash", str(src)], capture_output=True, check=False
    )
    return proc.returncode == 0


def _trash_native(src: Path) -> None:
    """Send ``src`` to the Recycle Bin via send2trash (Windows only).

    send2trash moves the file to the Recycle Bin when the drive has one and
    the file fits; oversized files are deleted outright, matching Explorer.
    It raises OSError on failure, re-raised here as TrashError so callers see
    one error type.
    """
    try:
        send2trash(str(src))
    except OSError as exc:
        raise TrashError(f"cannot trash {src.name}: {exc}") from exc


def trash_file(
    path: str | Path,
    trash_root: Path | None = None,
    backend: str = "auto",
) -> Path | None:
    """Move ``path`` into the trash; returns the manual-backend destination.

    ``backend`` is "auto" (Recycle Bin on Windows; gio first, manual
    fallback elsewhere), "gio" (no fallback) or "manual". An explicit
    ``trash_root`` implies "manual" on that root.
    """
    src = Path(path)
    if backend not in ("auto", "gio", "manual"):
        raise ValueError(f"unknown trash backend: {backend!r}")
    if not src.exists():
        raise TrashError(f"cannot trash {src.name}: no such file")
    if trash_root is not None or backend == "manual":
        root = Path(trash_root) if trash_root is not None else default_trash_root()
        return _trash_manual(src, root)
    if backend == "gio":
        gio = shutil.which("gio")
        if gio is None:
            raise TrashError("gio is not installed")
        proc = subprocess.run([gio, "trash", str(src)], capture_output=True, check=False)
        if proc.returncode != 0:
            err = proc.stderr.decode(errors="replace").strip()
            raise TrashError(f"gio trash failed: {err or proc.returncode}")
        return None
    if sys.platform == "win32":
        _trash_native(src)
        return None
    if _gio_trash(src):
        return None
    return _trash_manual(src, default_trash_root())


def _trash_manual(src: Path, root: Path) -> Path:
    """Minimal freedesktop trash move; returns the destination path."""
    files = root / _FILES
    info = root / _INFO
    try:
        files.mkdir(parents=True, exist_ok=True)
        info.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise TrashError(f"trash root {root} is not writable: {exc}") from exc

    dest = _collision(src.stem, src.suffix, files)
    try:
        shutil.move(str(src), str(dest))
    except OSError as exc:  # pragma: no cover - cross-device surprises
        raise TrashError(f"cannot move {src.name} to trash: {exc}") from exc

    info_file = info / (dest.name + ".trashinfo")
    deletion = datetime.now().astimezone().strftime("%Y-%m-%dT%H:%M:%S%z")
    try:
        info_file.write_text(
            f"[Trash Info]\nPath={quote(str(src.resolve()))}\nDeletionDate={deletion}\n",
            encoding="utf-8",
        )
    except OSError as exc:  # pragma: no cover
        raise TrashError(f"cannot write trash info for {src.name}: {exc}") from exc
    return dest


def trash_paths(
    paths: list[str | Path], trash_root: Path | None = None
) -> list[Path | None]:
    """Trash each path in order; raises TrashError on the first failure.

    Files already moved stay moved (no backend here offers rollback);
    the caller reports whatever moved before the error. Entries are None for
    Recycle Bin / gio trashed files, whose destination is not reported.
    """
    moved: list[Path | None] = []
    for p in paths:
        moved.append(trash_file(p, trash_root))
    return moved