"""Rev 6 performance gates and shutdown/load regressions (plan decision 10).

Budgets carry headroom over the user's live targets (startup < 1 s for 2000
images, selection < 200 ms @ 24 MP, edits < 100 ms): compute-bound gates are
tight, IO/decode-bound gates loose, timings are medians of 3 runs.
"""

from __future__ import annotations

import time
from pathlib import Path

import numpy as np
import pytest
from PIL import Image
from PySide6.QtWidgets import QApplication

from shutterbox import exporter, pipeline
from shutterbox.imagelist import _THUMB_PUMP_CAP, ImageList
from shutterbox.pipeline import Edits
from shutterbox.preview import PROXY_MAX, Preview

LIBRARY = Path("/home/spiros/tmp/Catalonia")


def _wait(cond, timeout_s: float = 20.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if cond():
            return True
        time.sleep(0.01)
    return cond()


def _median3(fn) -> float:
    return sorted(fn() for _ in range(3))[1]


def _big_jpeg() -> Path:
    if not LIBRARY.is_dir():
        pytest.skip("library directory not present")
    files = sorted(LIBRARY.glob("*.jpg"))
    if not files:
        pytest.skip("library has no JPEGs")
    return files[0]


def _small_jpegs(directory: Path, n: int) -> list[Path]:
    row = np.linspace(0, 255, 48, dtype=np.uint8)
    arr = np.tile(row, (48, 1))
    rgb = np.stack([arr, arr // 2, 255 - arr], -1)
    out = []
    for i in range(n):
        p = directory / f"img_{i:05d}.jpg"
        Image.fromarray(rgb).save(p, quality=80)
        out.append(p)
    return out


# -- LUT arithmetic ---------------------------------------------------------------
def test_linearise_lut_is_exact():
    codes = np.arange(256, dtype=np.uint8)
    got = pipeline.linearise(np.stack([codes, codes, codes], -1))
    ref = pipeline.srgb_to_linear(codes.astype(np.float32) / 255.0)
    assert np.array_equal(got[..., 0], ref)


def test_oetf_fast_within_half_lsb():
    rng = np.random.default_rng(7)
    lin = np.concatenate(
        [
            rng.uniform(0.0, 1.0, 20000),
            rng.uniform(0.0, 0.01, 5000),  # steep linear segment near black
        ]
    ).astype(np.float32)
    fast = pipeline.linear_to_srgb_fast(lin)
    ref = pipeline.linear_to_srgb(lin)
    assert np.max(np.abs(fast - ref)) * 255.0 < 0.5


def test_render_matches_reference_within_two_lsb():
    """Gather-chain render vs the pre-Rev-6 float chain.

    The uint8 code space quantises twice (OETF codes, then luma from codes)
    plus 1/4096 gain nodes: measured max 2 LSB on random fields, <=1 LSB on
    99.97% of pixels. Two LSB is ~0.8% of a step at the darkest code and
    invisible next to JPEG noise; chasing it would cost the render budget.
    """
    rng = np.random.default_rng(3)
    lin = rng.random((64, 64, 3), dtype=np.float32)
    cases = (
        Edits(),
        Edits(exposure_ev=1.0, wb_gain=(1.3, 1.0, 0.8), contrast=-30, shadows=40),
        Edits(contrast=50, shadows=-60),
    )
    for e in cases:
        got = pipeline.render(lin, e).astype(int)
        # reference: the pre-Rev-6 float chain, straight from the formulas
        srgb = pipeline.linear_to_srgb(pipeline.render_linear(lin, e))
        x = pipeline._apply_lut(pipeline.contrast_lut(e.contrast), srgb)
        lum = pipeline._apply_lut(
            pipeline.shadows_gain_lut(e.shadows),
            np.clip(x @ pipeline._SRGB_LUMA.astype(np.float32), 0.0, 1.0),
        )
        ref = np.clip(
            np.round(np.clip(x * lum[..., None], 0.0, 1.0) * 255.0), 0, 255
        ).astype(int)
        assert np.max(np.abs(got - ref)) <= 2


# -- render budgets ----------------------------------------------------------------
def test_proxy_render_budget(qapp, tmp_path):
    src = _big_jpeg()
    prev = Preview()
    prev.resize(800, 600)
    prev.show()
    prev.load(str(src))
    assert _wait(lambda: prev._lin_proxy is not None)

    def once():
        start = time.monotonic()
        prev._render_proxy()
        return time.monotonic() - start

    elapsed = _median3(once)
    prev.close()
    assert elapsed <= 0.100, f"proxy render took {elapsed * 1000:.0f} ms"


def test_selection_to_proxy_budget(qapp, tmp_path):
    src = _big_jpeg()
    elapsed = []
    for _ in range(3):
        prev = Preview()
        prev.resize(800, 600)
        prev.show()
        start = time.monotonic()
        prev.load(str(src))
        assert _wait(lambda: prev.display_pixmap() is not None
                    and not prev.display_pixmap().isNull())
        elapsed.append(time.monotonic() - start)
        prev.close()
    med = sorted(elapsed)[1]
    assert med <= 0.600, f"selection->proxy took {med * 1000:.0f} ms"


def test_draft_decode_budget(qapp):
    src = _big_jpeg()
    from PIL import ImageOps

    def once_job():
        start = time.monotonic()
        with Image.open(src) as im:
            im.draft("RGB", (PROXY_MAX, PROXY_MAX))
            im = ImageOps.exif_transpose(im)
            im.convert("RGB")
        return time.monotonic() - start

    elapsed = _median3(once_job)
    assert elapsed <= 0.250, f"draft decode took {elapsed * 1000:.0f} ms"


def test_edit_commit_to_proxy_budget(qapp, tmp_path):
    src = _big_jpeg()
    prev = Preview()
    prev.resize(800, 600)
    prev.show()
    prev.load(str(src))
    assert _wait(lambda: prev._lin_proxy is not None)

    def once():
        start = time.monotonic()
        prev.set_edits(Edits(exposure_ev=1.0 / 3.0))
        return time.monotonic() - start

    elapsed = _median3(once)
    prev.close()
    assert elapsed <= 0.100, f"commit->proxy took {elapsed * 1000:.0f} ms"


# -- demand-only full res ----------------------------------------------------------
def test_scene_rect_is_source_dims_from_first_pixel(qapp, tmp_path):
    """Rev 6 regression: the fast tier used to set the scene rect from the
    draft dimensions, so fit was wrong until the full tier corrected it."""
    src = _big_jpeg()
    with Image.open(src) as im:
        w, h = im.size
        ori = im.getexif().get(274, 1)
    if ori in (5, 6, 7, 8):
        w, h = h, w
    prev = Preview()
    prev.resize(800, 600)
    prev.show()
    prev.load(str(src))
    assert _wait(lambda: prev._lin_proxy is not None)
    rect = prev._scene.sceneRect()
    assert (rect.width(), rect.height()) == (w, h)
    scale_at_first_pixel = prev.scale_factor()
    assert _wait(lambda: prev._lin_full is not None)
    QApplication.processEvents()
    # the upgrade sharpens in place: same rect, same fit, no jump
    assert prev.scale_factor() == scale_at_first_pixel
    rect = prev._scene.sceneRect()
    assert (rect.width(), rect.height()) == (w, h)
    prev.close()


def test_full_res_triggers_past_proxy_scale(qapp, tmp_path):
    """Decision 14: zoom past the proxy's linear scale falls back to full
    res even below 100% (a 50% draft proxy at 55% view scale upscales)."""
    src = _big_jpeg()
    prev = Preview()
    prev.resize(800, 600)
    prev.show()
    calls = []
    real = prev._request_full

    def spy():
        started = (
            prev._full_inflight is None
            and prev._full_rendered != (prev._gen, prev._edits_gen)
            and prev._lin_full is not None
        )
        if started:
            calls.append(time.monotonic())
        real()

    prev._request_full = spy
    prev.load(str(src))
    assert _wait(lambda: prev._lin_proxy is not None and prev._lin_full is not None)
    r = prev._proxy_scale
    assert r < 0.9, "16 MP source should proxy-downscale well below 1"
    prev._apply_scale(r - 0.05)  # within proxy detail: stay on the proxy
    QApplication.processEvents()
    assert calls == [], "full-res render requested below the proxy scale"
    prev._apply_scale(r + 0.05)  # past it: fall back to the full file
    QApplication.processEvents()
    assert len(calls) == 1, "zoom past the proxy scale did not request full res"
    prev.close()


def test_full_res_is_demand_only(qapp, tmp_path):
    src = _big_jpeg()
    prev = Preview()
    prev.resize(800, 600)
    prev.show()
    prev.load(str(src))
    calls = []
    real = prev._request_full

    def spy():
        started = (
            prev._full_inflight is None
            and prev._full_rendered != (prev._gen, prev._edits_gen)
            and prev._lin_full is not None
        )
        if started:
            calls.append(time.monotonic())
        real()

    prev._request_full = spy
    assert _wait(lambda: prev._lin_full is not None)
    QApplication.processEvents()
    time.sleep(0.4)  # the old per-load/per-edit debounce would fire here
    QApplication.processEvents()
    assert calls == [], "full-res render started without a 1:1 demand"
    prev.set_edits(Edits(exposure_ev=1.0 / 3.0))
    QApplication.processEvents()
    assert calls == [], "full-res render started on edit while cold"
    prev.set_zoom_100()
    QApplication.processEvents()
    assert len(calls) == 1, "1:1 did not request the full-res render"
    prev.set_zoom_100()
    QApplication.processEvents()
    assert len(calls) == 1, "in-flight full-res render was re-requested"
    assert _wait(lambda: prev._full_pixmap is not None)
    prev.set_zoom_100()  # same snapshot already on screen: no re-render
    QApplication.processEvents()
    assert len(calls) == 1, "completed full-res render was re-requested"
    prev.close()


# -- thumbnail pump ------------------------------------------------------------------
def test_thumb_pump_caps_and_follows_viewport(qapp, tmp_path):
    _small_jpegs(tmp_path, 300)
    lst = ImageList()
    lst.resize(400, 600)
    lst.show()
    QApplication.processEvents()
    lst.open_directory(tmp_path)
    QApplication.processEvents()
    for _ in range(40):  # let the top-up timer run a few cycles
        QApplication.processEvents()
        assert len(lst._pending) <= _THUMB_PUMP_CAP
        time.sleep(0.01)
    first_span_cached = any(
        lst.path_of(r) in lst._cache for r in range(0, 12)
    )
    assert first_span_cached, "visible rows never got thumbnails"
    # scroll far away: the pump must follow, still capped
    lst.verticalScrollBar().setValue(lst.verticalScrollBar().maximum() // 2)
    QApplication.processEvents()
    for _ in range(60):
        QApplication.processEvents()
        assert len(lst._pending) <= _THUMB_PUMP_CAP
        row = next(
            (r for r in range(150, 160) if lst.path_of(r)), None
        )
        if row is not None and lst.path_of(row) in lst._cache:
            break
        time.sleep(0.01)
    assert row is not None and lst.path_of(row) in lst._cache, (
        "thumbnail pump did not follow the scroll: "
        f"sb={lst.verticalScrollBar().value()}/{lst.verticalScrollBar().maximum()} "
        f"span={lst._visible_span()} pending={len(lst._pending)} "
        f"cache={len(lst._cache)} count={lst.count()} row={row}"
    )
    lst.shutdown()
    lst.drain(5000)


def test_open_budget_2000_images(qapp, tmp_path):
    _small_jpegs(tmp_path, 2000)
    lst = ImageList()
    lst.resize(400, 600)
    lst.show()
    QApplication.processEvents()
    start = time.monotonic()
    n = lst.open_directory(tmp_path)
    elapsed = time.monotonic() - start
    QApplication.processEvents()
    assert n == 2000
    assert elapsed <= 1.0, f"2000-image open took {elapsed:.2f}s"
    lst.shutdown()
    lst.drain(2000)


# -- capture-time reshuffle ----------------------------------------------------------
def test_reshuffle_preserves_current_and_selection(qapp, tmp_path, monkeypatch):
    import subprocess

    for name, when in (
        ("a.jpg", "2020:01:01 10:00:00"),
        ("b.jpg", "2021:01:01 10:00:00"),
        ("c.jpg", "2019:01:01 10:00:00"),
    ):
        p = tmp_path / name
        Image.new("RGB", (60, 40), (120, 120, 120)).save(p, quality=90)
        subprocess.run(
            ["exiftool", "-overwrite_original", f"-DateTimeOriginal={when}", str(p)],
            capture_output=True, text=True, check=True,
        )
    real_batch = exporter.capture_times_batch
    slow = []

    def delayed(paths):
        time.sleep(0.3)  # keys must not block the list
        return real_batch(paths)

    monkeypatch.setattr(exporter, "capture_times_batch", delayed)
    lst = ImageList()
    lst.resize(400, 600)
    lst.show()
    lst.open_directory(tmp_path)
    QApplication.processEvents()
    assert lst._cap_keys == {}, "keys from another directory leaked in"
    # filename order while the worker is still out
    assert [lst.path_of(r) and Path(lst.path_of(r)).name
            for r in range(lst.count())] == ["a.jpg", "b.jpg", "c.jpg"]
    lst.select_row(2)  # c.jpg: current + selected before the reshuffle
    assert _wait(lambda: Path(lst.current_path()).name == "c.jpg"
                 and [Path(lst.path_of(r)).name for r in range(3)]
                 == ["c.jpg", "a.jpg", "b.jpg"]), "capture order never landed"
    assert Path(lst.current_path()).name == "c.jpg"
    assert [Path(p).name for p in lst.selected_paths()] == ["c.jpg"]
    # multi-selection must survive a reorder too (Rev 6 regression: the
    # current-item sync used to drop rows selected before it)
    lst.item(0).setSelected(True)
    lst.item(1).setSelected(True)
    cur_before = lst.current_path()
    sel_before = sorted(lst.selected_paths())
    rank = {lst.path_of(r): -r for r in range(lst.count())}
    lst._reorder(rank.get)
    assert sorted(lst.selected_paths()) == sel_before, "reorder dropped selection"
    assert lst.current_path() == cur_before, "reorder moved the current image"
    lst.shutdown()
    lst.drain(2000)


# -- shutdown --------------------------------------------------------------------------
def test_cancelled_jobs_never_emit(qapp, tmp_path):
    _small_jpegs(tmp_path, 3)
    lst = ImageList()
    lst.resize(400, 300)
    lst.show()
    lst.shutdown()
    seen = []
    lst._signals.thumb.connect(lambda p, img: seen.append(p))
    lst._queue_thumb(str(tmp_path / "img_00000.jpg"))
    lst._queue_thumb(str(tmp_path / "img_00001.jpg"))
    assert lst.drain(5000)
    QApplication.processEvents()
    assert lst._cache == {}, "cancelled job still decoded a thumbnail"
    assert not seen, "cancelled job still emitted"


def test_window_close_with_flood_is_quiet(qapp, tmp_path):
    from shutterbox.mainwindow import MainWindow

    _small_jpegs(tmp_path, 120)
    win = MainWindow()
    win.resize(1000, 700)
    win.show()
    win.open_directory(tmp_path)
    QApplication.processEvents()
    assert len(win._list._pending) > 0
    win.close()  # closeEvent cancels + drains; must not raise or spam
    QApplication.processEvents()
    assert win._list._signals.cancelled and win._preview._signals.cancelled