"""Application assembly: QApplication, settings, first directory, event loop.

Entry point: ``uv run shutterbox [DIR]`` or ``python -m shutterbox [DIR]``.
When DIR is given it is opened; otherwise the last directory remembered in
QSettings is restored (if it still exists). The color scheme is a persisted
preference set from View > Theme (:mod:`shutterbox.theme`).
"""

from __future__ import annotations

import sys
from pathlib import Path

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication, QMessageBox

from . import exporter, runtime
from .mainwindow import LAST_DIR_KEY, MainWindow

APP_NAME = "Shutterbox"


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    # Make a bundled exiftool visible before anything checks for it.
    runtime.prepare()
    app = QApplication.instance() or QApplication([sys.argv[0], *argv])
    app.setApplicationName(APP_NAME)
    app.setOrganizationName(APP_NAME)

    win = MainWindow()
    win.show()

    if not exporter.exiftool_available():
        QMessageBox.warning(
            win,
            "exiftool missing",
            "exiftool was not found on PATH: export and rotation will be "
            "unavailable until it is installed.",
        )

    directory = argv[0] if argv else ""
    if not directory:
        last = QSettings().value(LAST_DIR_KEY, "")
        if last and Path(str(last)).is_dir():
            directory = str(last)
    if directory and Path(directory).is_dir():
        win.open_directory(directory)

    return app.exec()