"""FreeDesktop trash backend (manual), per Probe 1.

Probe 1 findings on this machine: ``gio trash`` exists but refuses this
filesystem ("system internal mounts"); ``trash-put`` is absent;
``~/.local/share/Trash`` exists and accepts manual entries. The manual
backend is therefore primary here.

Single-filesystem assumption (plan): the app works with one folder at a
time on the same filesystem as the home trash, so there is no per-mount
``.Trash-<uid>`` handling. The trash root is a parameter so tests can point
it at a temporary directory instead of the real one.
"""

from __future__ import annotations

import shutil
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


def trash_file(path: str | Path, trash_root: Path | None = None) -> Path:
    """Move ``path`` into the freedesktop trash; returns the trash path."""
    src = Path(path)
    if not src.exists():
        raise TrashError(f"cannot trash {src.name}: no such file")
    root = Path(trash_root) if trash_root is not None else default_trash_root()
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
) -> list[Path]:
    """Trash each path in order; raises TrashError on the first failure.

    Files already moved stay moved (the freedesktop trash has no rollback);
    the caller reports whatever moved before the error.
    """
    moved: list[Path] = []
    for p in paths:
        moved.append(trash_file(p, trash_root))
    return moved
