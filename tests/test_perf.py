"""LUT accuracy gates and full-res / thumbnail / shutdown regressions.

The LUT tests pin the gather-chain arithmetic against the float reference
(linearise exact; OETF and full render within an LSB budget). The full-res
tests cover the proxy cull, demand-only decode, the stale-completion guard
and zoom restore; the thumbnail pump pins its queue cap; the shutdown tests
pin that cancelled jobs never emit under load.
"""

from __future__ import annotations

import time
from pathlib import Path

import numpy as np
import pytest
from PIL import Image
from PySide6.QtWidgets import QApplication

from shutterbox import pipeline
from shutterbox.imagelist import _THUMB_PUMP_CAP, ImageList
from shutterbox.pipeline import Edits
from shutterbox.preview import Preview



def _wait(cond, timeout_s: float = 20.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if cond():
            return True
        time.sleep(0.01)
    return cond()


def _layered_jpeg(tmp_path, monkeypatch, w=640, h=480) -> Path:
    """Synthetic source with two tiers: PROXY_MAX shrinks so even a small
    image proxies down and 1:1 demands the full res."""
    monkeypatch.setattr("shutterbox.preview.PROXY_MAX", 300)
    p = tmp_path / "layered.jpg"
    x = np.linspace(0, 255, w, dtype=np.uint8)
    row = np.tile(x, (h, 1))
    arr = np.stack([row, row // 2, np.full((h, w), 128, np.uint8)], -1)
    Image.fromarray(arr).save(p, quality=95)
    return p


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


def test_oetf_render_within_one_lsb():
    """The production OETF reproduces the float sRGB curve within 1 LSB.

    render() with default edits is the OETF stage alone (shadows and
    saturation short-circuit at 0), so this pins the uint8 OETF table
    against linear_to_srgb on adversarial fields, including the steep
    near-black linear segment.
    """
    rng = np.random.default_rng(7)
    lin = np.concatenate(
        [
            rng.uniform(0.0, 1.0, (8000, 3)),
            rng.uniform(0.0, 0.01, (2000, 3)),  # steep linear segment near black
        ]
    ).astype(np.float32)
    got = pipeline.render(lin, Edits()).astype(np.float32)
    ref = pipeline.linear_to_srgb(lin) * 255.0
    assert np.max(np.abs(got - ref)) < 1.0


def test_render_matches_reference_within_two_lsb():
    """Gather-chain render vs the pre-Rev-6 float chain.

    The uint8 code space quantises twice (OETF codes, then luma from codes)
    plus 1/4096 gain nodes: measured max 2 LSB on random fields, <=1 LSB on
    99.97% of pixels. Two LSB is ~0.8% of a step at the darkest code and
    invisible next to JPEG noise; chasing it would cost the render budget.
    The monotone iterated contrast blend keeps this budget at CONTRAST_SLOPE_MAX
    = 3.0 (the old single-blend curve at that slope measured 5 LSB).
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


def test_full_res_triggers_past_proxy_scale(qapp, tmp_path, monkeypatch):
    """Zoom past the proxy's linear scale falls back to full
    res even below 100% (a 50% draft proxy at 55% view scale upscales)."""
    src = _layered_jpeg(tmp_path, monkeypatch)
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
    assert r < 0.9, "source should proxy-downscale well below 1"
    prev._apply_scale(r - 0.05)  # within proxy detail: stay on the proxy
    QApplication.processEvents()
    assert calls == [], "full-res render requested below the proxy scale"
    prev._apply_scale(r + 0.05)  # past it: fall back to the full file
    QApplication.processEvents()
    assert len(calls) == 1, "zoom past the proxy scale did not request full res"
    prev.close()


def test_full_res_is_demand_only(qapp, tmp_path, monkeypatch):
    src = _layered_jpeg(tmp_path, monkeypatch)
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


def test_stale_full_completion_keeps_inflight(qapp, tmp_path, monkeypatch):
    """Regression: a full-res job landing with a stale edits_gen cleared
    _full_inflight even though a newer job for the same gen was still in
    flight; the next request then started a duplicate render of the same
    snapshot (both landed, the second re-showing identical pixels)."""
    src = _layered_jpeg(tmp_path, monkeypatch)
    prev = Preview()
    prev.resize(800, 600)
    prev.show()
    prev.load(str(src))
    assert _wait(lambda: prev._lin_full is not None)

    # capture jobs instead of running them, so completions are driven by
    # hand and the test stays deterministic
    started: list = []

    class _FakePool:
        @staticmethod
        def globalInstance():
            return _FakePool()

        def start(self, job):
            started.append(job)

    monkeypatch.setattr("shutterbox.preview.QThreadPool", _FakePool)

    prev._request_full()  # job A for the current snapshot
    assert len(started) == 1
    inflight_a = prev._full_inflight

    # an edit during the render: job B for the newer snapshot supersedes A
    prev.set_edits(Edits(exposure_ev=1.0 / 3.0))
    prev._request_full()
    assert len(started) == 2
    inflight_b = prev._full_inflight
    assert inflight_b != inflight_a

    # job A lands with its stale edits_gen: its result is dropped, and the
    # in-flight marker must survive for job B
    h, w = prev._lin_full.shape[:2]
    prev._on_full(prev._gen, inflight_a[1], np.full((h, w, 3), 128, np.uint8))
    assert (
        prev._full_inflight == inflight_b
    ), "stale completion cleared the in-flight job"

    # the next request dedupes against B instead of starting a duplicate
    prev._request_full()
    assert len(started) == 2, "a duplicate render of the in-flight snapshot started"
    prev.close()


def test_deep_zoom_out_then_in_restores_full(qapp, tmp_path, monkeypatch):
    """Regression: deep zoom-out culls the full-res buffer; the next demand
    past the proxy scale must re-decode it instead of dead-ending on the
    missing buffer (the view stayed blurry until reload)."""
    src = _layered_jpeg(tmp_path, monkeypatch)
    prev = Preview()
    prev.resize(800, 600)
    prev.show()
    prev.load(str(src))
    assert _wait(lambda: prev.linear_full() is not None)
    r = prev._proxy_scale
    prev._apply_scale(0.05 * r)  # below the 0.1*cull threshold
    assert prev.linear_full() is None and prev.full_pixmap() is None, "not culled"
    prev._apply_scale(1.5 * r)  # past the proxy scale: demand full res again
    assert _wait(lambda: prev.linear_full() is not None), (
        "buffer never repopulated after the cull"
    )
    assert _wait(lambda: prev.full_pixmap() is not None), (
        "full-res render never landed after the re-decode"
    )
    assert prev.full_pixmap().width() > prev._lin_proxy.shape[1], (
        "render still uses the proxy tier"
    )
    prev.close()


# -- thumbnail pump ------------------------------------------------------------------
def test_thumb_pump_caps_and_follows_viewport(qapp, tmp_path):
    _small_jpegs(tmp_path, 90)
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
    mid = lst.count() // 2
    for _ in range(60):
        QApplication.processEvents()
        assert len(lst._pending) <= _THUMB_PUMP_CAP
        row = next((r for r in range(mid, mid + 10) if lst.path_of(r)), None)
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
