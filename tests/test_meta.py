"""Header-only piexif metadata reads (orientation, capture time)."""

from datetime import datetime

import piexif
import pytest
from PIL import Image

from shutterbox import exporter, meta, rotate

WANT_2020 = datetime.strptime("2020:01:02 03:04:05", "%Y:%m:%d %H:%M:%S").timestamp()
WANT_2021 = datetime.strptime("2021:06:07 08:09:10", "%Y:%m:%d %H:%M:%S").timestamp()


def _write_jpeg(path, size=(600, 400), orient=None, capture=None):
    zeroth = {piexif.ImageIFD.Orientation: orient} if orient else {}
    exif = {}
    if capture:
        exif[piexif.ExifIFD.DateTimeOriginal] = capture
    d = {"0th": zeroth, "1st": {}}
    if exif:
        d["Exif"] = exif
    exif_bytes = piexif.dump(d) if (zeroth or exif) else None
    img = Image.new("RGB", size, (90, 90, 90))
    if exif_bytes is None:
        img.save(path, "JPEG")
    else:
        img.save(path, "JPEG", exif=exif_bytes)
    return path


def test_orientation_via_piexif(tmp_path):
    path = _write_jpeg(tmp_path / "a.jpg", orient=6)
    assert meta.orientation(path) == 6
    assert rotate.current_orientation(path) == 6


def test_orientation_absent_is_upright(tmp_path):
    path = _write_jpeg(tmp_path / "b.jpg")
    assert meta.orientation(path) == 1


def test_orientation_falls_back_for_non_jpeg(tmp_path):
    # piexif only knows JPEG; a PNG must still read through the PIL path
    path = tmp_path / "c.png"
    Image.new("RGB", (40, 30), (90, 90, 90)).save(path)
    assert meta.orientation(path) is None
    assert rotate.current_orientation(path) == 1


def test_capture_time_via_piexif(tmp_path):
    path = _write_jpeg(tmp_path / "d.jpg", capture="2020:01:02 03:04:05")
    assert meta.capture_time(path) == WANT_2020
    assert exporter.capture_time(path) == WANT_2020


def test_parse_capture_time_tolerates_non_string_input():
    # piexif can hand back None for a malformed tag value: a wrong type
    # must yield None, not raise AttributeError
    assert meta.parse_capture_time(None) is None
    assert meta.parse_capture_time(123) is None
    assert meta.parse_capture_time(b"2020:01:02 03:04:05") == WANT_2020
    assert meta.parse_capture_time("2020:01:02 03:04:05") == WANT_2020


def test_capture_batch_needs_no_exiftool(tmp_path, monkeypatch):
    a = _write_jpeg(tmp_path / "a.jpg", capture="2020:01:02 03:04:05")
    b = _write_jpeg(tmp_path / "b.jpg", capture="2021:06:07 08:09:10")

    def no_exiftool(*args, **kwargs):
        raise AssertionError("exiftool must not be spawned")

    monkeypatch.setattr(exporter.subprocess, "run", no_exiftool)
    assert exporter.capture_times_batch([a, b]) == [WANT_2020, WANT_2021]


def test_capture_batch_miss_without_exiftool_tolerated(tmp_path, monkeypatch):
    b = _write_jpeg(tmp_path / "b.jpg")

    def gone(*args, **kwargs):
        raise FileNotFoundError("exiftool")

    monkeypatch.setattr(exporter.subprocess, "run", gone)
    assert exporter.capture_times_batch([b]) == [None]


@pytest.mark.skipif(
    not exporter.exiftool_available(), reason="exiftool not installed"
)
def test_capture_batch_falls_back_to_exiftool_for_misses(tmp_path, monkeypatch):
    a = _write_jpeg(tmp_path / "a.jpg", capture="2020:01:02 03:04:05")
    png = tmp_path / "b.png"
    Image.new("RGB", (8, 8), (90, 90, 90)).save(png)
    calls = []
    real = exporter.subprocess.run

    def spy(cmd, **kwargs):
        calls.append(cmd)
        return real(cmd, **kwargs)

    monkeypatch.setattr(exporter.subprocess, "run", spy)
    assert exporter.capture_times_batch([a, png]) == [WANT_2020, None]
    assert len(calls) == 1 and str(png) in calls[0], "only the misses go to exiftool"
