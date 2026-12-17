"""Shared fixtures for the Shutterbox test suite."""

import sys
from pathlib import Path

import pytest
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication

# tools/ lives at the repo root, outside the installed package
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@pytest.fixture(scope="module")
def qapp(tmp_path_factory):
    app = QApplication.instance() or QApplication([])
    app.setOrganizationName("ShutterboxTests")
    app.setApplicationName("shutterbox-tests")
    QSettings.setPath(
        QSettings.IniFormat, QSettings.UserScope, str(tmp_path_factory.mktemp("qsettings"))
    )
    # QSettings() defaults to NativeFormat on this platform; without this
    # the tests would read/write the real ~/.config instead of the sandbox
    QSettings.setPath(
        QSettings.NativeFormat, QSettings.UserScope, str(tmp_path_factory.mktemp("qsettings"))
    )
    yield app