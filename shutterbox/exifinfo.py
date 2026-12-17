"""EXIF info-bar fields, read in process with PIL (plan decisions 9, 19).

One permanent status-bar widget shows ``Model · WB · time · f/ · ISO · mm · KB``
with missing tags rendered as ``–`` in fixed slots. The WB slot resolves in
this order: an EXIF ColorTemperature tag wins; else the WhiteBalance mode
string, with a K value appended when the mode maps onto the nominal K map
below. ``Auto`` shows the mode string with no K.

The nominal map is the Nikon D5600 reference manual table (Color
Temperature section); Nikon states all values are approximate. The mode
enums were verified against this machine's exiftool: tag 41987 (new EXIF)
uses 0=Auto, 1=Manual, while the older tag 4198 uses the classic scene
enum (1=Daylight … 10=Shade).
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image

MISSING = "–"

# Nikon D5600 reference manual, Color Temperature section (plan decision 9).
NOMINAL_K = {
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

# EXIF 41987 (new EXIF WhiteBalance), verified against exiftool.
WB_MODE_NEW = {0: "Auto", 1: "Manual"}
# EXIF 4198 (classic scene enum).
WB_MODE_OLD = {
    1: "Daylight",
    2: "Fluorescent",
    3: "Tungsten",
    4: "Flash",
    9: "Cloudy",
    10: "Shade",
}
# Classic scene modes onto nominal-map entries.
WB_TO_NOMINAL = {
    "Daylight": "direct sunlight",
    "Fluorescent": "white fluorescent",
    "Tungsten": "incandescent",
    "Flash": "flash",
    "Cloudy": "cloudy",
    "Shade": "shade",
}

MODEL_TAG = 272
DATE_TIME_ORIGINAL = 36867
F_NUMBER = 33437
ISO_TAG = 34855
FOCAL_35MM = 41986
FOCAL_LENGTH = 37386
COLOR_TEMPERATURE = 4203
WB_NEW = 41987
WB_OLD = 4198


def _num(value) -> str:
    try:
        return f"{float(value):g}"
    except (TypeError, ValueError):
        return MISSING


def wb_slot(exif, ifd) -> str:
    """The WB slot text for one image's EXIF dicts."""
    ct = ifd.get(COLOR_TEMPERATURE)
    # PIL hands rationals back as IFDRational, neither int nor float
    if ct is not None:
        try:
            ct_value = float(ct)
        except (TypeError, ValueError):
            ct_value = 0.0
        if ct_value > 0:
            return f"{_num(ct_value)} K"
    if WB_NEW in ifd:
        mode = WB_MODE_NEW.get(ifd[WB_NEW])
        if mode is None:
            return MISSING
        return "Auto" if mode == "Auto" else mode
    if WB_OLD in ifd:
        mode = WB_MODE_OLD.get(ifd[WB_OLD])
        if mode is None:
            return MISSING
        key = WB_TO_NOMINAL.get(mode)
        k = NOMINAL_K.get(key) if key is not None else None
        return f"{mode} {k} K" if k else mode
    return MISSING


def info_slots(path: str | Path) -> list[str]:
    """The seven info-bar slots for ``path``, missing tags as MISSING."""
    path = Path(path)
    with Image.open(path) as im:
        exif = im.getexif()
        ifd = exif.get_ifd(0x8769)
        model = str(exif.get(MODEL_TAG)) if exif.get(MODEL_TAG) else MISSING
        wb = wb_slot(exif, ifd)
        dt = str(ifd.get(DATE_TIME_ORIGINAL)) if ifd.get(DATE_TIME_ORIGINAL) else MISSING
        fnum = ifd.get(F_NUMBER)
        f_slot = f"f/{_num(fnum)}" if fnum else MISSING
        iso = ifd.get(ISO_TAG)
        iso_slot = str(iso) if iso else MISSING
        mm = ifd.get(FOCAL_35MM)
        if not mm:
            # some files carry a 0 placeholder (or none) for the 35mm
            # equivalent; exiftool derives one, we fall back to the real
            # focal length rather than invent a crop factor.
            mm = ifd.get(FOCAL_LENGTH)
        mm_slot = f"{_num(mm)} mm" if mm else MISSING
    kb = path.stat().st_size / 1024
    return [model, wb, dt, f_slot, iso_slot, mm_slot, f"{kb:.0f} KB"]


def info_text(slots: list[str]) -> str:
    return " · ".join(slots)