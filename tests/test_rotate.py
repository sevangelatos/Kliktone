"""Stage 3 checks: Orientation composition and the info-bar fields."""

from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from shutterbox import exifinfo, rotate
from shutterbox.pipeline import load_jpeg

REAL_PHOTO = Path("/home/spiros/tmp/Catalonia/DSC_9779.JPG")


def _jpeg(path: Path, w: int = 60, h: int = 40) -> Path:
    x = np.linspace(0, 255, w, dtype=np.uint8)
    y = np.linspace(0, 255, h, dtype=np.uint8)
    arr = np.stack(
        [np.tile(x, (h, 1)), np.tile(y[:, None], (1, w)), np.full((h, w), 128, np.uint8)],
        -1,
    ).astype(np.uint8)
    Image.fromarray(arr).save(path, quality=95)
    return path


def _pixels_hash(path: Path) -> str:
    return hashlib.sha256(load_jpeg(path).tobytes()).hexdigest()


def test_orientation_composition_table(tmp_path):
    p = _jpeg(tmp_path / "a.jpg")
    assert rotate.current_orientation(p) == 1  # no tag reads as 1
    assert rotate.composed_orientation(p, "right") == 6
    assert rotate.composed_orientation(p, "left") == 8
    # right then left restores the original tag, pixels untouched
    h0 = _pixels_hash(p)
    rotate.rotate_file(p, "right")
    rotate.rotate_file(p, "right")
    rotate.rotate_file(p, "right")
    rotate.rotate_file(p, "right")
    assert rotate.current_orientation(p) == 1
    assert _pixels_hash(p) == h0
    # the cycle visits every orientation in group order
    seen = []
    for _ in range(4):
        seen.append(rotate.composed_orientation(p, "right"))
        rotate.rotate_file(p, "right")
    assert seen == [6, 3, 8, 1]


def test_orientation_8_composes_per_group_product(tmp_path):
    p = _jpeg(tmp_path / "o8.jpg")
    subprocess.run(
        ["exiftool", "-overwrite_original", "-Orientation#=8", str(p)],
        check=True,
        capture_output=True,
    )
    assert rotate.current_orientation(p) == 8
    assert rotate.composed_orientation(p, "right") == 1
    assert rotate.composed_orientation(p, "left") == 3


def test_rotate_failure_leaves_file_untouched(tmp_path, monkeypatch):
    p = _jpeg(tmp_path / "a.jpg")
    before = p.read_bytes()
    monkeypatch.setattr(rotate.shutil, "which", lambda _: None)
    with pytest.raises(rotate.RotateError):
        rotate.rotate_file(p, "right")
    assert p.read_bytes() == before


def test_rotate_readonly_dir_fails(tmp_path):
    p = _jpeg(tmp_path / "ro.jpg")
    before = p.read_bytes()
    os.chmod(tmp_path, 0o555)
    try:
        with pytest.raises(rotate.RotateError):
            rotate.rotate_file(p, "right")
        assert p.read_bytes() == before
    finally:
        os.chmod(tmp_path, 0o755)


def test_nominal_map_equals_plan_table():
    assert exifinfo.NOMINAL_K == {
        "sodium": 2700,
        "incandescent": 3000,
        "white fluorescent": 3700,
        "cool-white": 4200,
        "day-white": 5000,
        "direct sunlight": 5200,
        "flash": 5400,
        "cloudy": 6000,
        "daylight fluorescent": 6500,
        "mercury-vapor": 7200,
        "shade": 8000,
    }


def test_wb_slot_resolution():
    empty = ({}, {})
    assert exifinfo.wb_slot(*empty) == exifinfo.MISSING
    # new EXIF: 0=Auto shows the mode string with no K, 1=Manual has no map K
    assert exifinfo.wb_slot(*({}, {41987: 0})) == "Auto"
    assert exifinfo.wb_slot(*({}, {41987: 1})) == "Manual"
    assert exifinfo.wb_slot(*({}, {41987: 7})) == exifinfo.MISSING
    # classic enum maps onto the nominal table
    assert exifinfo.wb_slot(*({}, {4198: 9})) == "Cloudy 6000 K"
    assert exifinfo.wb_slot(*({}, {4198: 10})) == "Shade 8000 K"
    assert exifinfo.wb_slot(*({}, {4198: 4})) == "Flash 5400 K"
    # a ColorTemperature tag wins over everything
    assert exifinfo.wb_slot(*({}, {41987: 0, 4203: 5570})) == "5570 K"
    assert exifinfo.wb_slot(*({}, {4198: 9, 4203: 4000})) == "4000 K"


def test_wb_slot_color_temperature_rational():
    # regression: PIL returns rationals as IFDRational, which is neither
    # int nor float; the isinstance guard used to skip the tag entirely
    from PIL.TiffImagePlugin import IFDRational

    assert exifinfo.wb_slot(*({}, {41987: 1, 4203: IFDRational(5570, 1)})) == "5570 K"
    assert exifinfo.wb_slot(*({}, {41987: 1, 4203: IFDRational(0, 1)})) == "Manual"


def test_info_slots_missing_tags(tmp_path):
    p = _jpeg(tmp_path / "bare.jpg")
    slots = exifinfo.info_slots(p)
    assert slots[0] == exifinfo.MISSING  # model
    assert slots[1] == exifinfo.MISSING  # wb
    assert slots[2] == exifinfo.MISSING  # time
    assert slots[3] == exifinfo.MISSING  # f/
    assert slots[4] == exifinfo.MISSING  # iso
    assert slots[5] == exifinfo.MISSING  # mm
    assert slots[6].endswith(" KB")
    # a phone-style fixture: Auto WB, model and ISO present
    q = _jpeg(tmp_path / "phone.jpg")
    im = Image.open(q)
    ex = im.getexif()
    ex[272] = "iPhone 12"
    ifd = ex.get_ifd(0x8769)
    ifd[41987] = 0
    ifd[34855] = 64
    ifd[33437] = 1.6
    im.save(q, exif=ex, quality=95)
    slots = exifinfo.info_slots(q)
    assert slots[0] == "iPhone 12"
    assert slots[1] == "Auto"
    assert slots[3] == "f/1.6"
    assert slots[4] == "64"


@pytest.mark.skipif(not REAL_PHOTO.exists(), reason="real library photo not present")
def test_info_slots_real_photo():
    slots = exifinfo.info_slots(REAL_PHOTO)
    assert slots[0] == "NIKON D3300"
    assert slots[1] == "Manual"  # EXIF 41987 == 1
    assert slots[2].startswith("2026:12:15 17:25:19")
    assert slots[3] == "f/4.5"
    assert slots[4] == "100"
    assert slots[5] == "102 mm"  # 35mm-equiv tag is 0: real focal length
    assert slots[6].endswith(" KB")
    text = exifinfo.info_text(slots)
    assert text.count(" · ") == 6