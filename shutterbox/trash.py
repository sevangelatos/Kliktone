"""Trash backend: ``gio trash`` when available, manual freedesktop fallback.

Probe 1 (Rev 5) found ``gio trash`` refusing this filesystem and ``trash-put``
absent, so a manual freedesktop backend was written. Re-probed 2026-12-17:
gio 2.72 trashes files on this filesystem correctly (restorable ``.trashinfo``
entries in ``~/.local/share/Trash``), so the standard tool is primary again
and the manual backend remains the fallback for machines without gio.
Passing ``trash_root`` pins the manual backend to that root (tests, custom
roots); ``backend="manual"`` forces it otherwise.

Neither Qt nor the Python standard library exposes a trash API, so there is
no in-process cross-platform option; a future port to macOS/Windows would go
through send2trash or per-platform APIs. This app is Linux-only for now.
"""

from __future__ import annotations

import shutil
import subprocess
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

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


def trash_file(
    path: str | Path,
    trash_root: Path | None = None,
    backend: str = "auto",
) -> Path | None:
    """Move ``path`` into the trash; returns the manual-backend destination.

    ``backend`` is "auto" (gio first, manual fallback), "gio" (no fallback)
    or "manual". An explicit ``trash_root`` implies "manual" on that root.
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

    Files already moved stay moved (the freedesktop trash has no rollback);
    the caller reports whatever moved before the error. Entries are None for
    gio-trashed files, whose destination gio does not report.
    """
    moved: list[Path | None] = []
    for p in paths:
        moved.append(trash_file(p, trash_root))
    return moved
