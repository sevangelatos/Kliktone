"""Checks for external_editor.py.

Covers the settings round-trip, the stale-path fallback, and the launch
routing (configured program vs. system default) with injected fakes, so no
test spawns a real editor.
"""

from __future__ import annotations

import subprocess

import pytest
from PySide6.QtCore import QSettings

from shutterbox.external_editor import (
    EDITOR_KEY,
    ExternalEditorError,
    clear_editor,
    load_editor,
    open_with_editor,
    save_editor,
    saved_editor,
)


@pytest.fixture(autouse=True)
def _clean_editor_key():
    yield
    QSettings().remove(EDITOR_KEY)
    QSettings().sync()


def test_settings_roundtrip(qapp, tmp_path):
    editor = tmp_path / "myeditor"
    editor.write_text("")
    assert saved_editor() is None
    assert load_editor() is None
    save_editor(editor)
    assert saved_editor() == str(editor)
    assert load_editor() == str(editor)
    clear_editor()
    assert saved_editor() is None
    assert load_editor() is None


def test_stale_editor_reads_as_none(qapp, tmp_path):
    gone = tmp_path / "gone"
    gone.write_text("")
    save_editor(gone)
    gone.unlink()
    # the raw value survives for a status-bar explanation ...
    assert saved_editor() == str(gone)
    # ... but never launches: callers fall back to the system default
    assert load_editor() is None


def test_configured_editor_gets_path_as_sole_argument(qapp, tmp_path):
    calls = []

    def fake_popen(cmd, **kwargs):
        calls.append((cmd, kwargs))

    img = tmp_path / "a.jpg"
    open_with_editor(img, editor="/usr/bin/true", popen=fake_popen)
    assert len(calls) == 1
    cmd, kwargs = calls[0]
    assert cmd == ["/usr/bin/true", str(img)]
    assert kwargs["start_new_session"] is True
    assert kwargs["stdout"] is subprocess.DEVNULL


def test_default_opener_receives_path(qapp, tmp_path):
    seen = []

    def opener(path):
        seen.append(path)
        return True

    img = tmp_path / "a.jpg"
    open_with_editor(img, opener=opener)
    assert seen == [img]


def test_open_failure_raises(qapp, tmp_path):
    img = tmp_path / "a.jpg"
    with pytest.raises(ExternalEditorError):
        open_with_editor(img, opener=lambda p: False)

    def boom(cmd, **kwargs):
        raise OSError("nope")

    with pytest.raises(ExternalEditorError):
        open_with_editor(img, editor="/bin/false", popen=boom)