"""Application assembly: QApplication, settings, first directory, event loop.

Entry point: ``uv run shutterbox [DIR]`` or ``python -m shutterbox [DIR]``.
When DIR is given it is opened; otherwise the last directory remembered in
QSettings is restored (if it still exists). The color scheme is a persisted
preference set from View > Theme (:mod:`shutterbox.theme`).
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication, QMessageBox

from . import exporter, runtime
from .mainwindow import LAST_DIR_KEY, MainWindow

APP_NAME = "Shutterbox"


def _ensure_settings_writable() -> None:
    """Point QSettings at a writable backend when the native one denies writes.

    Observed in policy-restricted environments: HKCU writes are denied for this
    process, so the registry backend drops every write (status AccessError) and
    preferences never survive a restart. When that happens, switch QSettings to
    its own IniFormat backend in the first writable candidate directory so
    preferences (theme, last dir, sort, favorites) still persist. Healthy
    machines keep the native backend and this returns immediately.
    """
    probe = QSettings()
    probe.setValue("__shutterbox_writable_probe__", "1")
    probe.sync()
    if probe.status() == QSettings.NoError:
        probe.remove("__shutterbox_writable_probe__")
        probe.sync()
        return
    candidates = []
    for var in ("LOCALAPPDATA", "APPDATA"):
        base = os.environ.get(var)
        if base:
            candidates.append(Path(base) / APP_NAME)
    # Last resort: a dot-dir beside the project tree (the workspace root),
    # outside the repo itself.
    candidates.append(Path(__file__).resolve().parents[2] / f".{APP_NAME}")
    for cand in candidates:
        try:
            cand.mkdir(parents=True, exist_ok=True)
            test = cand / "__writable_probe__"
            test.write_text("x")
            test.unlink()
        except OSError:
            continue
        QSettings.setDefaultFormat(QSettings.IniFormat)
        QSettings.setPath(QSettings.IniFormat, QSettings.UserScope, str(cand))
        return


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    # Make a bundled exiftool visible before anything checks for it.
    runtime.prepare()
    app = QApplication.instance() or QApplication([sys.argv[0], *argv])
    app.setApplicationName(APP_NAME)
    app.setOrganizationName(APP_NAME)
    _ensure_settings_writable()

    win = MainWindow()
    win.show()

    if not exporter.exiftool_available():
        QMessageBox.warning(
            win,
            "exiftool missing",
            "exiftool was not found on PATH: export and rotation will be "
            "unavailable until it is installed.\n\n" + runtime.install_hint(),
        )

    directory = argv[0] if argv else ""
    if not directory:
        last = QSettings().value(LAST_DIR_KEY, "")
        if last and Path(str(last)).is_dir():
            directory = str(last)
    if directory:
        if Path(directory).is_dir():
            win.open_directory(directory)
        else:
            win.statusBar().showMessage(f"not a folder: {directory}", 8000)

    return app.exec()