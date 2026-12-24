"""Stage 3 exporter tests (exiftool present on this machine)."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from shutterbox import exporter, meta, sidecar
from shutterbox.pipeline import Edits

pytestmark = pytest.mark.skipif(
    not exporter.exiftool_available(), reason="exiftool not installed"
)


def _src_jpeg(path: Path, w: int = 300, h: int = 200, capture: str | None = None) -> Path:
    x = np.linspace(0, 255, w, dtype=np.uint8)
    arr = np.stack([np.tile(x, (h, 1)), (np.tile(x, (h, 1)) // 2), np.full((h, w), 128, np.uint8)], -1)
    Image.fromarray(arr).save(path, quality=95)
    if capture:
        subprocess.run(
            ["exiftool", "-overwrite_original", f"-DateTimeOriginal={capture}", str(path)],
            check=True, capture_output=True,
        )
    return path


def _exif(path: Path, *tags: str) -> list[str]:
    out = subprocess.run(
        ["exiftool", "-s", "-s", "-s"] + [f"-{t}" for t in tags] + [str(path)],
        capture_output=True, text=True, check=True,
    )
    return [line.strip() for line in out.stdout.splitlines()]


def _orientation(path: Path) -> int | None:
    """Numeric EXIF orientation via PIL (exiftool's name table is unreliable
    on this build: it misnames value 1 as 'Rotate 180')."""
    with Image.open(path) as im:
        return im.getexif().get(274)


def test_jpeg_export_metadata_dims_mtime(tmp_path):
    src = _src_jpeg(tmp_path / "a.jpg", capture="2020:01:02 03:04:05")
    out = exporter.export(src, tmp_path / "out")
    assert out.exists() and out.suffix == ".jpg"
    assert _orientation(out) == 1
    assert _exif(out, "DateTimeOriginal") == ["2020:01:02 03:04:05"]
    with Image.open(out) as im:
        assert im.size == (300, 200)
    cap = exporter.capture_time(src)
    assert cap is not None
    assert abs(out.stat().st_mtime - cap) <= 2.0


def test_capture_time_failure_does_not_fail_export(tmp_path, monkeypatch):
    # the capture-time read runs after dst is written and metadata-complete;
    # a failing exiftool there must not fail the export (its contract raises
    # ExportError only) or invite a retry duplicate via collision_path
    src = _src_jpeg(tmp_path / "a.jpg")  # no EXIF time: piexif misses
    monkeypatch.setattr(meta, "capture_time", lambda _path: None)
    real_run = subprocess.run

    def run(cmd, **kwargs):
        if "-DateTimeOriginal" in cmd and "-TagsFromFile" not in cmd:
            raise subprocess.CalledProcessError(1, cmd)
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(exporter.subprocess, "run", run)
    out = exporter.export(src, tmp_path / "out")
    assert out.exists()
    # the stamp never landed: the read failed before returning a time
    assert time.time() - out.stat().st_mtime < 60


def test_quality_honoured(tmp_path):
    src = _src_jpeg(tmp_path / "q.jpg", 800, 600)
    low = exporter.export(src, tmp_path / "o1", fmt="JPEG", quality=50)
    high = exporter.export(src, tmp_path / "o2", fmt="JPEG", quality=95)
    assert low.stat().st_size < high.stat().st_size * 0.8


def test_downscale_never_upscales(tmp_path):
    src = _src_jpeg(tmp_path / "big.jpg", 3000, 2000)
    out = exporter.export(src, tmp_path / "o", downscale_on=True, cap=1024)
    with Image.open(out) as im:
        w, h = im.size
    assert abs(w - 1024) <= 1 and abs(h - round(1024 * 2000 / 3000)) <= 1
    assert abs(w / h - 3000 / 2000) < 0.01
    out2 = exporter.export(src, tmp_path / "o2", downscale_on=True, cap=4000)
    with Image.open(out2) as im:
        assert im.size == (3000, 2000)  # never upscale


def test_collision_suffix(tmp_path):
    src = _src_jpeg(tmp_path / "a.jpg")
    first = exporter.export(src, tmp_path / "out")
    second = exporter.export(src, tmp_path / "out")
    assert first.name == "a.jpg"
    assert second.name == "a-2.jpg"


def test_overwrite_replaces_existing_jpeg(tmp_path):
    # overwrite=True keeps the destination name and replaces whatever is
    # there; the default path (test_collision_suffix) still suffixes.
    src = _src_jpeg(tmp_path / "a.jpg")
    dst = tmp_path / "out"
    dst.mkdir()
    (dst / "a.jpg").write_bytes(b"existing")

    out = exporter.export(src, dst, overwrite=True)
    assert out == dst / "a.jpg"
    assert out.read_bytes() != b"existing"  # the old bytes were replaced
    assert not (dst / "a-2.jpg").exists()   # nothing was suffixed


def test_overwrite_passthrough_replaces_existing(tmp_path):
    # the byte-for-byte copy path honours overwrite the same way.
    src = _src_jpeg(tmp_path / "a.jpg", 64, 48)
    dst = tmp_path / "out"
    dst.mkdir()
    (dst / "a.jpg").write_bytes(b"existing")

    out = exporter.export(src, dst, passthrough=True, overwrite=True)
    assert out.name == "a.jpg"
    assert out.read_bytes() == src.read_bytes()


def test_heic_export(tmp_path):
    src = _src_jpeg(tmp_path / "h.jpg", capture="2021:06:07 08:09:10")
    out = exporter.export(src, tmp_path / "out", fmt="HEIC", quality=50)
    assert out.suffix == ".heic"
    with Image.open(out) as im:
        assert im.size == (300, 200)
    assert _orientation(out) == 1
    cap = exporter.capture_time(src)
    assert abs(out.stat().st_mtime - cap) <= 2.0
    # Probe 2: exiftool carries MakerNotes from the source when present;
    # a synthetic source has none, so we only assert the tag pipeline works.
    assert _exif(out, "DateTimeOriginal") == ["2021:06:07 08:09:10"]


def test_missing_exiftool_aborts_cleanly(tmp_path, monkeypatch):
    src = _src_jpeg(tmp_path / "a.jpg")
    monkeypatch.setattr(exporter, "exiftool_available", lambda: False)
    with pytest.raises(exporter.ExportError, match="exiftool"):
        exporter.export(src, tmp_path / "out")
    assert not (tmp_path / "out").exists()
    assert list(tmp_path.glob("out*")) == []


@pytest.mark.skipif(sys.platform == "win32", reason="Windows does not enforce read-only directories via chmod")
def test_unwritable_destination(tmp_path):
    src = _src_jpeg(tmp_path / "a.jpg")
    dst = tmp_path / "ro"
    dst.mkdir()
    dst.chmod(0o500)
    try:
        with pytest.raises(exporter.ExportError):
            exporter.export(src, dst)
    finally:
        dst.chmod(0o700)
    assert src.exists()
    with Image.open(src) as im:
        assert im.size == (300, 200)


def test_corrupt_source(tmp_path):
    src = tmp_path / "bad.jpg"
    src.write_bytes(b"\xff\xd8garbage")
    with pytest.raises(exporter.ExportError):
        exporter.export(src, tmp_path / "out")


def test_edits_are_applied(tmp_path):
    src = _src_jpeg(tmp_path / "e.jpg", 200, 100)
    from shutterbox.sidecar import save as save_sidecar

    save_sidecar(src, Edits(exposure_ev=1.0))
    out = exporter.export(src, tmp_path / "out")
    with Image.open(out) as im:
        arr = np.array(im)
    with Image.open(src) as im0:
        base = np.array(im0)
    assert arr.mean() > base.mean()  # +1 EV brightens


REAL_PHOTO = Path("/home/spiros/tmp/Catalonia/DSC_9779.JPG")


@pytest.mark.skipif(not REAL_PHOTO.exists(), reason="real library photo not present")
def test_real_photo_makernotes_and_orientation(tmp_path):
    """Real Nikon JPEG: orientation 8 baked to 1, MakerNotes carried over."""
    import json

    assert _orientation(REAL_PHOTO) == 8
    out = exporter.export(REAL_PHOTO, tmp_path / "out")
    assert _orientation(out) == 1
    with Image.open(out) as im:
        # source is 6000x4000 with orientation 8; baked pixels are portrait
        assert im.size == (4000, 6000)  # never upscale, never re-rotate
    meta = json.loads(
        subprocess.run(
            ["exiftool", "-j", str(out)], capture_output=True, text=True, check=True
        ).stdout
    )[0]
    # -j is flat: MakerNotes tags appear by name (Nikon: MakerNoteVersion,
    # ShutterCount, ...). Their presence proves the MakerNotes carry-over.
    assert meta.get("MakerNoteVersion") is not None
    assert meta.get("DateTimeOriginal")


@pytest.mark.skipif(not REAL_PHOTO.exists(), reason="real library photo not present")

def test_capture_times_batch_matches_source_not_basename(tmp_path):
    # regression: matching by basename alone collapses two files that share
    # a name across directories onto one timestamp
    d1 = tmp_path / "one"
    d2 = tmp_path / "two"
    d1.mkdir()
    d2.mkdir()
    a = _src_jpeg(d1 / "x.jpg", capture="2020:01:02 03:04:05")
    b = _src_jpeg(d2 / "x.jpg", capture="2021:06:07 08:09:10")
    c = _src_jpeg(d2 / "untagged.jpg")
    times = exporter.capture_times_batch([a, b, c])
    assert times == [exporter.capture_time(a), exporter.capture_time(b), None]
    assert times[0] < times[1]


# -- passthrough: byte-for-byte copy of unedited JPEGs --------------------------


def test_passthrough_copies_bytes_and_stamps_capture_mtime(tmp_path, monkeypatch):
    src = _src_jpeg(tmp_path / "a.jpg", 64, 48, "2020:01:02 03:04:05")

    # The mtime must come from the piexif header read only: if the copy
    # ever reached for the exiftool-fallback wrapper, this raises.
    def _no_fallback(_path):
        raise AssertionError("exiftool fallback must not run for passthrough")

    monkeypatch.setattr(exporter, "capture_time", _no_fallback)

    out = exporter.export(src, tmp_path / "out", passthrough=True)
    assert out.read_bytes() == src.read_bytes()
    cap = meta.capture_time(src)
    assert cap is not None
    assert abs(out.stat().st_mtime - cap) <= 2.0


def test_passthrough_without_capture_tag_keeps_source_mtime(tmp_path):
    src = _src_jpeg(tmp_path / "a.jpg", 64, 48)
    old = 1600000000.0
    os.utime(src, (old, old))

    out = exporter.export(src, tmp_path / "out", passthrough=True)
    assert out.read_bytes() == src.read_bytes()
    assert abs(out.stat().st_mtime - old) <= 1.0


def test_passthrough_ignored_for_edited_sidecar(tmp_path):
    src = _src_jpeg(tmp_path / "a.jpg", 640, 480)
    sidecar.save(src, Edits(exposure_ev=1.0))

    out = exporter.export(src, tmp_path / "out", passthrough=True)
    assert out.name == "a.jpg"
    assert out.read_bytes() != src.read_bytes()


def test_passthrough_copies_favorite_with_default_edits(tmp_path):
    src = _src_jpeg(tmp_path / "a.jpg", 64, 48)
    sidecar.save(src, Edits(), favorite=True)

    out = exporter.export(src, tmp_path / "out", passthrough=True)
    assert out.read_bytes() == src.read_bytes()


def test_passthrough_carries_orientation_tag(tmp_path):
    src = _src_jpeg(tmp_path / "a.jpg", 64, 48)
    # Numeric spelling: the bare -Orientation#6 is invalid on this exiftool
    # build and silently no-ops (see rotate.py).
    subprocess.run(
        ["exiftool", "-overwrite_original", "-Orientation#=6", str(src)],
        check=True,
        capture_output=True,
    )

    out = exporter.export(src, tmp_path / "out", passthrough=True)
    assert out.read_bytes() == src.read_bytes()
    assert _orientation(out) == 6


def test_passthrough_falls_through_for_heic_and_downscale(tmp_path):
    src = _src_jpeg(tmp_path / "a.jpg", 800, 600)

    out_heic = exporter.export(src, tmp_path / "out_heic", fmt="HEIC", passthrough=True)
    assert out_heic.suffix == ".heic"
    assert out_heic.read_bytes() != src.read_bytes()

    out_small = exporter.export(
        src, tmp_path / "out_small", downscale_on=True, cap=100, passthrough=True
    )
    with Image.open(out_small) as im:
        assert max(im.size) == 100
    assert out_small.stat().st_size < src.stat().st_size
    assert out_small.read_bytes() != src.read_bytes()


def test_passthrough_ignored_for_heic_source_with_jpeg_output(tmp_path):
    # A HEIC source must never be byte-copied into a .jpg even with
    # passthrough on: the suffix guard sends it down the normal path.
    jpeg = _src_jpeg(tmp_path / "src.jpg", 64, 48)
    heic = exporter.export(jpeg, tmp_path / "heic", fmt="HEIC")

    out = exporter.export(heic, tmp_path / "out", fmt="JPEG", passthrough=True)
    assert out.name == "src.jpg"
    assert out.read_bytes() != heic.read_bytes()
    with Image.open(out) as im:
        assert im.format == "JPEG"


def test_passthrough_collision_suffix(tmp_path):
    src = _src_jpeg(tmp_path / "a.jpg", 64, 48)
    dst = tmp_path / "out"
    dst.mkdir()
    (dst / "a.jpg").write_bytes(b"existing")

    out = exporter.export(src, dst, passthrough=True)
    assert out.name == "a-2.jpg"
    assert out.read_bytes() == src.read_bytes()
    assert (dst / "a.jpg").read_bytes() == b"existing"


def test_passthrough_normalises_jpeg_extension(tmp_path):
    src = _src_jpeg(tmp_path / "photo.jpeg", 64, 48)

    out = exporter.export(src, tmp_path / "out", passthrough=True)
    assert out.name == "photo.jpg"
    assert out.read_bytes() == src.read_bytes()


def test_passthrough_still_requires_exiftool(tmp_path, monkeypatch):
    src = _src_jpeg(tmp_path / "a.jpg", 64, 48)
    monkeypatch.setattr(exporter, "exiftool_available", lambda: False)

    with pytest.raises(exporter.ExportError, match="exiftool"):
        exporter.export(src, tmp_path / "out", passthrough=True)
    assert not (tmp_path / "out").exists()
    assert list(tmp_path.glob("out*")) == []
