"""Open a file with an external editor.

Default: the system default application for the file, via Qt's
``QDesktopServices`` (ShellExecute on Windows, xdg-open / the desktop
portal on Linux). Configurable: a program chosen by the user, stored in
QSettings under :data:`EDITOR_KEY`, launched detached with the file path as
its only argument -- the same launch pattern as :mod:`filemgr`.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any, Callable

from PySide6.QtCore import QSettings, QUrl
from PySide6.QtGui import QDesktopServices

EDITOR_KEY = "ui/external_editor"


class ExternalEditorError(RuntimeError):
    """The external editor could not be started."""


def saved_editor() -> str | None:
    """The raw stored editor path, or None when unset."""
    raw = QSettings().value(EDITOR_KEY, "")
    path = str(raw).strip() if raw else ""
    return path or None


def load_editor() -> str | None:
    """The stored editor path when it still exists; else None.

    A stale path (program uninstalled or moved) reads as None so callers
    fall back to the system default; :func:`saved_editor` still returns it
    for a status-bar explanation.
    """
    path = saved_editor()
    if path is None or not Path(path).exists():
        return None
    return path


def save_editor(path: str | Path) -> None:
    """Store *path* as the configured editor."""
    QSettings().setValue(EDITOR_KEY, str(path))
    QSettings().sync()


def clear_editor() -> None:
    """Remove the configured editor; the system default takes over."""
    QSettings().remove(EDITOR_KEY)
    QSettings().sync()


def _default_opener(path: Path) -> bool:
    return QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))


def open_with_editor(
    path: str | Path,
    *,
    editor: str | None = None,
    opener: Callable[[Path], bool] | None = None,
    popen: Callable[..., Any] | None = None,
) -> None:
    """Open *path* in *editor*, or in the system default when *editor* is None.

    *editor*, *opener* and *popen* are injectable for tests. Raises
    ExternalEditorError when the launch fails.
    """
    path = Path(path)
    if editor:
        popen = popen or subprocess.Popen
        try:
            popen(
                [editor, str(path)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as exc:
            raise ExternalEditorError(f"cannot start {editor}: {exc}") from exc
        return
    opener = opener or _default_opener
    if not opener(path):
        raise ExternalEditorError(f"no application available to open {path}")