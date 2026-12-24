"""Trash: send2trash for the system trash; manual freedesktop for pinned roots.

Delete routes through ``send2trash``, which sends files to the Recycle Bin on
Windows, the Trash on macOS, and gio/freedesktop on Linux — restorable,
headless (no dialogs), and oversized files are deleted outright exactly like
the platform file manager does. Its Windows backend uses ``SHFileOperationW``
with ``FOF_ALLOWUNDO`` (or ``IFileOperation`` when pywin32 is installed) and
converts long paths via ``GetShortPathNameW``, so MAX_PATH is not a limit.

Passing ``trash_root`` pins a minimal manual freedesktop backend to that root
(tests, custom roots), which send2trash cannot target.
"""

from __future__ import annotations

import shutil
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from send2trash import send2trash

_FILES = "files"
_INFO = "info"


class TrashError(RuntimeError):
    """Raised when a file cannot be moved to the trash."""


def _collision(stem: str, suffix: str, files: Path) -> Path:
    dest = files / f"{stem}{suffix}"
    n = 2
    while dest.exists():
        dest = files / f"{stem}-{n}{suffix}"
        n += 1
    return dest


def trash_file(path: str | Path, trash_root: Path | None = None) -> Path | None:
    """Move ``path`` into the trash; returns the manual-backend destination.

    Without ``trash_root`` the file goes to the system trash via send2trash
    (Recycle Bin on Windows, Trash on macOS, gio/freedesktop on Linux). A
    ``trash_root`` pins the manual freedesktop backend to that root instead.
    """
    src = Path(path)
    if not src.exists():
        raise TrashError(f"cannot trash {src.name}: no such file")
    if trash_root is not None:
        return _trash_manual(src, Path(trash_root))
    try:
        send2trash(str(src))
    except OSError as exc:
        raise TrashError(f"cannot trash {src.name}: {exc}") from exc
    return None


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
    system-trashed files, whose destination is not reported.
    """
    moved: list[Path | None] = []
    for p in paths:
        moved.append(trash_file(p, trash_root))
    return moved