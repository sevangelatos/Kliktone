"""Shared fixtures for the Shutterbox test suite."""

import sys
from pathlib import Path

import pytest
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication

# tools/ lives at the repo root, outside the installed package
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# The vendored ExifTool distribution (third_party/exiftool, gitignored)
# stands in for a system install on machines without one. Make it visible
# on PATH before collection so the skipif marks in test_exporter,
# test_rotate and test_meta evaluate against a real exiftool.
from shutterbox import runtime

runtime.prepare()


@pytest.fixture(scope="module")
def qapp(tmp_path_factory):
    app = QApplication.instance() or QApplication([])
    app.setOrganizationName("ShutterboxTests")
    app.setApplicationName("shutterbox-tests")
    # Force the ini format and sandbox it to one temp dir. The native format
    # is the registry on Windows and ~/.config on Linux; neither is writable
    # in every environment (and both leak state between runs), while ini is
    # hermetic and behaves identically on every platform.
    QSettings.setDefaultFormat(QSettings.IniFormat)
    QSettings.setPath(
        QSettings.IniFormat, QSettings.UserScope, str(tmp_path_factory.mktemp("qsettings"))
    )
    yield app
