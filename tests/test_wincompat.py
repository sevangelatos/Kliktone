"""Windows-compatibility regressions for the exiftool subprocess call sites.

Three hardening rules are covered (see runtime.py): CREATE_NO_WINDOW so
console exiftool spawns do not flash a window, UTF-8 decoding of exiftool
output, and 8.3 short names for READ-only arguments (the Windows ExifTool
build is ANSI and mangles names outside the system code page). Write
targets must keep the real path: -overwrite_original on a short name
renames the file (runtime.short_path).
"""

from __future__ import annotations

import locale
import shutil
import subprocess
import sys
import types
from datetime import datetime
from pathlib import Path

import numpy as np
import piexif
import pytest
from PIL import Image

from shutterbox import exporter, meta, rotate, runtime

IS_WIN = sys.platform == "win32"
HAS_EXIFTOOL = shutil.which("exiftool") is not None


def _jpeg(path: Path, exif: bytes | None = None) -> Path:
    arr = np.full((8, 8, 3), 128, np.uint8)
    img = Image.fromarray(arr)
    # Passing exif=None explicitly trips PIL (it len()s the value); omit it.
    if exif is None:
        img.save(path, quality=90)
    else:
        img.save(path, quality=90, exif=exif)
    return path


def _exif(time_str: bytes = b"2024:06:01 12:00:00") -> bytes:
    # piexif.dump wants every sub-dict present; GPS/Interop must be {}
    # (None breaks it) while thumbnail stays None.
    return piexif.dump(
        {
            "0th": {piexif.ImageIFD.DateTime: time_str},
            "Exif": {piexif.ExifIFD.DateTimeOriginal: time_str},
            "GPS": {},
            "1st": {},
            "Interop": {},
            "thumbnail": None,
        }
    )


def _orient_exif(orientation: int) -> bytes:
    return piexif.dump(
        {
            "0th": {piexif.ImageIFD.Orientation: orientation},
            "Exif": {},
            "GPS": {},
            "1st": {},
            "Interop": {},
            "thumbnail": None,
        }
    )


class _RunRecorder:
    """Stands in for subprocess.run; records (cmd, kwargs) per call."""

    def __init__(self, stdout: str = "", returncode: int = 0):
        self.calls: list[tuple[list[str], dict]] = []
        self._stdout = stdout
        self._returncode = returncode

    def __call__(self, cmd, *args, **kwargs):
        self.calls.append(([str(a) for a in cmd], kwargs))
        return types.SimpleNamespace(
            stdout=self._stdout, stderr="", returncode=self._returncode
        )


# --- runtime.no_window ---------------------------------------------------


@pytest.mark.skipif(not IS_WIN, reason="Windows-only flag")
def test_no_window_sets_create_no_window():
    assert runtime.no_window() == {"creationflags": subprocess.CREATE_NO_WINDOW}


@pytest.mark.skipif(IS_WIN, reason="non-Windows side")
def test_no_window_empty_elsewhere():
    assert runtime.no_window() == {}


# --- runtime.short_path ---------------------------------------------------


@pytest.mark.skipif(IS_WIN, reason="non-Windows side")
def test_short_path_identity_elsewhere(tmp_path):
    p = tmp_path / "写真_テスト.jpg"
    p.write_bytes(b"x")
    assert runtime.short_path(p) == str(p)


@pytest.mark.skipif(not IS_WIN, reason="Windows-only")
def test_short_path_shortens_non_codepage_name(tmp_path):
    p = _jpeg(tmp_path / "写真_テスト.jpg")
    short = runtime.short_path(p)
    if short == str(p):
        pytest.skip("volume does not generate 8.3 short names")
    assert short.isascii()
    assert Path(short).samefile(p)
    assert runtime.short_path(short) == short  # idempotent


@pytest.mark.skipif(not IS_WIN, reason="Windows-only")
def test_short_path_keeps_codepage_encodable_names(tmp_path):
    # Names inside the system code page survive exiftool's ANSI argument
    # conversion, so they keep the long path - no needless 8.3 aliasing
    # (and callers asserting on the exact argv keep working).
    p = _jpeg(tmp_path / "photo.jpg")
    assert runtime.short_path(p) == str(p)


# --- runtime.path_problem --------------------------------------------------


@pytest.mark.skipif(not IS_WIN, reason="Windows-only")
def test_path_problem_flags_non_codepage_names():
    assert runtime.path_problem("写真_テスト.jpg") is not None
    assert runtime.path_problem(r"C:\pics\写真.jpg") is not None
    assert runtime.path_problem(r"C:\pics\photo.jpg") is None


@pytest.mark.skipif(not IS_WIN, reason="Windows-only")
def test_path_problem_allows_codepage_names():
    # Latin-1 characters sit inside cp1252: no false alarm on Western Windows.
    enc = locale.getpreferredencoding(False)
    try:
        "café.jpg".encode(enc, "strict")
    except UnicodeEncodeError:
        pytest.skip(f"system code page {enc} cannot encode Latin-1")
    assert runtime.path_problem("café.jpg") is None


@pytest.mark.skipif(IS_WIN, reason="non-Windows side")
def test_path_problem_none_elsewhere():
    assert runtime.path_problem("写真_テスト.jpg") is None


# --- subprocess call sites (recorded, no real exiftool needed) --------------


def test_capture_time_fallback_uses_hardened_run(tmp_path, monkeypatch):
    p = _jpeg(tmp_path / "plain.jpg")  # no EXIF time: piexif misses, exiftool runs
    rec = _RunRecorder(stdout="2024:06:01 12:00:00\n")
    monkeypatch.setattr(subprocess, "run", rec)
    value = exporter.capture_time(p)
    assert value is not None
    cmd, kwargs = rec.calls[0]
    assert kwargs.get("encoding") == "utf-8"
    assert kwargs.get("errors") == "replace"
    if IS_WIN:
        assert kwargs.get("creationflags") == subprocess.CREATE_NO_WINDOW
        assert cmd[-1] == runtime.short_path(p)
    else:
        assert "creationflags" not in kwargs
        assert cmd[-1] == str(p)


def test_capture_time_tries_later_tags_before_giving_up(tmp_path, monkeypatch):
    # exiftool emits one line per requested tag; an unparseable first line
    # must not hide a parseable later one (CAPTURE_TAGS order)
    p = _jpeg(tmp_path / "plain.jpg")  # no EXIF time: piexif misses, exiftool runs
    rec = _RunRecorder(stdout="not-a-date\n2024:06:01 12:00:00\n")
    monkeypatch.setattr(subprocess, "run", rec)
    assert exporter.capture_time(p) == datetime(2024, 6, 1, 12, 0, 0).timestamp()


def test_rotate_write_target_keeps_real_path(tmp_path, monkeypatch):
    p = _jpeg(tmp_path / "写真_テスト.jpg", _exif())
    monkeypatch.setattr(shutil, "which", lambda name: "exiftool")
    rec = _RunRecorder()
    monkeypatch.setattr(subprocess, "run", rec)
    new = rotate.rotate_file(p, "right")
    assert new == 6  # orientation 1 + right turn = 6
    cmd, kwargs = rec.calls[0]
    assert kwargs.get("encoding") == "utf-8"
    assert kwargs.get("errors") == "replace"
    if IS_WIN:
        assert kwargs.get("creationflags") == subprocess.CREATE_NO_WINDOW
    assert cmd[-1] == str(p)  # a write never gets the 8.3 short name


def test_metadata_pass_shortens_src_not_dst(tmp_path, monkeypatch):
    src = _jpeg(tmp_path / "写真_テスト.jpg", _exif())
    dst = tmp_path / "out.jpg"
    rec = _RunRecorder()
    monkeypatch.setattr(subprocess, "run", rec)
    exporter._metadata_pass(dst, src, 8, 8)
    cmd, kwargs = rec.calls[0]
    assert kwargs.get("encoding") == "utf-8"
    assert kwargs.get("errors") == "replace"
    if IS_WIN:
        assert kwargs.get("creationflags") == subprocess.CREATE_NO_WINDOW
        short = runtime.short_path(src)
        assert short in cmd
        if short != str(src):
            assert str(src) not in cmd
    assert str(dst) in cmd  # the write target keeps the real path


# --- real-exiftool read path (the non-ASCII regression) ---------------------


@pytest.mark.skipif(not HAS_EXIFTOOL, reason="exiftool not installed")
def test_capture_times_batch_reads_codepage_escape_name(tmp_path, monkeypatch):
    # The Windows ExifTool build is ANSI: the long name arrives mangled and
    # the read fails. The 8.3 short name fixes reads, file left intact.
    p = _jpeg(tmp_path / "写真_テスト.jpg", _exif())
    if IS_WIN and runtime.short_path(p) == str(p):
        pytest.skip("volume does not generate 8.3 short names")
    expected = meta.parse_capture_time("2024:06:01 12:00:00")
    # Force the exiftool pass: pretend the piexif header read found nothing.
    monkeypatch.setattr(meta, "capture_time", lambda path: None)
    times = exporter.capture_times_batch([str(p)])
    assert times == [expected]
    assert p.exists()  # reads never touch the file


@pytest.mark.skipif(not HAS_EXIFTOOL, reason="exiftool not installed")
def test_capture_times_batch_duplicate_basenames(tmp_path, monkeypatch):
    # exiftool echoes SourceFile with forward slashes while str(Path) keeps
    # backslashes on Windows, so exact matching only worked on POSIX; the
    # basename fallback misattributed duplicate basenames there.
    d1 = tmp_path / "folder one"
    d2 = tmp_path / "folder two"
    d1.mkdir()
    d2.mkdir()
    p1 = _jpeg(d1 / "photo.jpg", _exif(b"2024:06:01 12:00:00"))
    p2 = _jpeg(d2 / "photo.jpg", _exif(b"2024:06:01 13:30:00"))
    monkeypatch.setattr(meta, "capture_time", lambda path: None)
    t1 = meta.parse_capture_time("2024:06:01 12:00:00")
    t2 = meta.parse_capture_time("2024:06:01 13:30:00")
    times = exporter.capture_times_batch([str(p1), str(p2)])
    assert times == [t1, t2]


# --- write-path limitation fails cleanly and actionably ----------------------


@pytest.mark.skipif(not IS_WIN or not HAS_EXIFTOOL, reason="Windows + exiftool")
def test_rotate_unicode_name_fails_cleanly_with_hint(tmp_path):
    # Writes never get a short name (that would rename the file), so a name
    # outside the code page fails cleanly - with a hint, file intact.
    p = _jpeg(tmp_path / "写真_テスト.jpg", _exif())
    if runtime.path_problem(p) is None:
        pytest.skip("system code page can represent the name")
    before = p.read_bytes()
    with pytest.raises(rotate.RotateError) as excinfo:
        rotate.rotate_file(p, "right")
    assert "rename" in str(excinfo.value)
    assert p.read_bytes() == before  # the failed write left the file intact


@pytest.mark.skipif(not HAS_EXIFTOOL, reason="exiftool")
@pytest.mark.parametrize("orientation", [2, 4, 5, 7, 0, 9])
def test_rotate_non_group_orientation_fails_cleanly(tmp_path, orientation):
    # mirrored orientations (2/4/5/7) and malformed values are outside the
    # quarter-turn group: rotate_file must raise RotateError (which _rotate
    # reports on the status bar), not leak a KeyError out of the table
    p = _jpeg(tmp_path / "mirror.jpg", _orient_exif(orientation))
    before = p.read_bytes()
    with pytest.raises(rotate.RotateError, match=f"orientation {orientation}"):
        rotate.rotate_file(p, "right")
    assert p.read_bytes() == before  # the failed rotation left the file intact
