"""The embedded EXIF thumbnail fast path and its fallbacks."""

import io
import time

import numpy as np
import piexif
from PIL import Image, ImageOps

from shutterbox.imagelist import THUMB_PX, embedded_thumbnail


def _write_jpeg(path, full_size, full_color, thumb=None, orient=None):
    exif_bytes = None
    zeroth = {piexif.ImageIFD.Orientation: orient} if orient else {}
    exif_dict = {"0th": zeroth, "1st": {}}
    if thumb is not None:
        exif_dict["thumbnail"] = thumb
    if zeroth or thumb is not None:
        exif_bytes = piexif.dump(exif_dict)
    img = Image.new("RGB", full_size, full_color)
    if exif_bytes is None:
        img.save(path, "JPEG")
    else:
        img.save(path, "JPEG", exif=exif_bytes)
    return path


def _thumb_blob(color, size=(200, 150)):
    bio = io.BytesIO()
    Image.new("RGB", size, color).save(bio, "JPEG")
    return bio.getvalue()


def _qimage_rgb(img):
    return np.frombuffer(img.constBits(), np.uint8).reshape(
        img.height(), img.width(), 3
    ).astype(int)


def _close(got, want, tol=8):
    return all(abs(g - w) <= tol for g, w in zip(got, want))


def test_embedded_thumbnail_used_when_present(tmp_path):
    path = _write_jpeg(
        tmp_path / "a.jpg", (600, 400), (200, 0, 0), thumb=_thumb_blob((0, 180, 0))
    )
    img = embedded_thumbnail(path)
    assert img is not None
    assert max(img.width(), img.height()) <= THUMB_PX
    arr = _qimage_rgb(img)
    assert _close(tuple(arr[img.height() // 2, img.width() // 2]), (0, 180, 0))


def test_embedded_thumbnail_absent_falls_back(tmp_path):
    path = _write_jpeg(tmp_path / "b.jpg", (600, 400), (200, 0, 0))
    assert embedded_thumbnail(path) is None


def test_embedded_thumbnail_too_small_is_rejected(tmp_path):
    path = _write_jpeg(
        tmp_path / "c.jpg",
        (600, 400),
        (200, 0, 0),
        thumb=_thumb_blob((0, 180, 0), size=(64, 48)),
    )
    assert embedded_thumbnail(path) is None, "never upscale an undersized thumb"


def test_embedded_thumbnail_parse_error_falls_back(tmp_path, monkeypatch):
    import shutterbox.imagelist as il

    path = _write_jpeg(
        tmp_path / "d.jpg", (600, 400), (200, 0, 0), thumb=_thumb_blob((0, 180, 0))
    )

    def boom(_path):
        raise RuntimeError("parse exploded")

    monkeypatch.setattr(il.piexif, "load", boom)
    assert embedded_thumbnail(path) is None


def test_embedded_thumbnail_orientation_matches_pillow(tmp_path):
    two = Image.new("RGB", (200, 150), (0, 0, 200))
    two.paste(Image.new("RGB", (100, 150), (200, 0, 0)), (0, 0))
    bio = io.BytesIO()
    two.save(bio, "JPEG")
    blob = bio.getvalue()
    path = _write_jpeg(
        tmp_path / "e.jpg", (600, 400), (10, 10, 10), thumb=blob, orient=6
    )
    got = embedded_thumbnail(path)
    ref_im = Image.open(io.BytesIO(blob))
    ref_im.info["exif"] = piexif.dump({"0th": {piexif.ImageIFD.Orientation: 6}})
    ref = ImageOps.exif_transpose(ref_im)
    ref.thumbnail((THUMB_PX, THUMB_PX))
    ref_arr = np.array(ref.convert("RGB"), dtype=np.uint8).astype(int)
    got_arr = _qimage_rgb(got)
    assert got_arr.shape == ref_arr.shape
    assert np.abs(got_arr - ref_arr).max() <= 8


def test_list_prefers_embedded_thumbnail(qapp, tmp_path):
    from shutterbox.mainwindow import MainWindow

    _write_jpeg(
        tmp_path / "a.jpg", (600, 400), (200, 0, 0), thumb=_thumb_blob((0, 180, 0))
    )
    _write_jpeg(tmp_path / "b.jpg", (600, 400), (200, 0, 0))
    win = MainWindow()
    win.open_directory(str(tmp_path))

    def icons_ready():
        return all(
            not win._list.item(r).icon().pixmap(THUMB_PX, THUMB_PX).isNull()
            for r in (0, 1)
        )

    # the refill is debounced, so poll until both thumbnails landed
    deadline = time.monotonic() + 10
    while not icons_ready() and time.monotonic() < deadline:
        qapp.processEvents()
        win._list.wait_for_thumbs(500)
        time.sleep(0.02)
    assert icons_ready(), "thumbnails never arrived"

    def center(row):
        img = win._list.item(row).icon().pixmap(THUMB_PX, THUMB_PX).toImage()
        c = img.pixelColor(img.width() // 2, img.height() // 2)
        return (c.red(), c.green(), c.blue())

    assert _close(center(0), (0, 180, 0)), "embedded thumb wins when present"
    assert _close(center(1), (200, 0, 0)), "full decode is the fallback"