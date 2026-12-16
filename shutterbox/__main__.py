"""Shutterbox entry point.

Usage: ``uv run shutterbox [DIR]``
"""

from __future__ import annotations

import sys

APP_TITLE = "Shutterbox — quick photo editor"


def build_window() -> "QMainWindow":  # noqa: F821
    """Return the main window. Stage 0: a QMainWindow with a placeholder
    label (offscreen grabs do not render window decorations, so the title
    is shown as content to keep the screenshot smoke check meaningful).
    Replaced by the real UI in Stage 2."""
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QLabel, QMainWindow

    window = QMainWindow()
    window.setWindowTitle(APP_TITLE)
    placeholder = QLabel(APP_TITLE)
    placeholder.setAlignment(Qt.AlignCenter)
    window.setCentralWidget(placeholder)
    window.resize(1200, 760)
    return window


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else list(argv)
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([sys.argv[0], *args])
    window = build_window()
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
