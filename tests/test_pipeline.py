"""Stage 1 checks for pipeline.py (plan: Rev 5 Stage 1 Checks)."""

from __future__ import annotations

import io
import time

import numpy as np
import pytest
from PIL import Image

from shutterbox.pipeline import (
    CONTRAST_SLOPE_MAX,
    DEFAULT_EDITS,
    EV_MAX,
    EV_MIN,
    K_DEFAULT,
    K_MAX,
    K_MIN,
    K_STEP,
    TINT_MAX,
    TINT_MIN,
    TINT_STEP,
    TONE_LUT_SIZE,
    Edits,
    blackbody_rgb,
    contrast_lut,
    deviation_from_neutral,
    gains_from_mean,
    invert_gains,
    linear_to_srgb,
    linearise,
    load_jpeg,
    render,
    render_linear,
    shadows_gain_lut,
    srgb_to_linear,
    wb_gains,
)

# ---------------------------------------------------------------- helpers

LUMA = np.array([0.2126, 0.7152, 0.0722])


def _gradient() -> np.ndarray:
    x = np.linspace(0, 255, 64, dtype=np.uint8)
    y = np.linspace(0, 255, 48, dtype=np.uint8)
    xx, yy = np.meshgrid(x, y)
    return np.stack([xx, yy, (xx.astype(np.int32) + yy.astype(np.int32)) // 2], -1).astype(
        np.uint8
    )


# ---------------------------------------------------------------- identity


def test_identity_default_edits_and_grid_default_k():
    assert K_DEFAULT == 5500
    assert (K_DEFAULT - K_MIN) % K_STEP == 0  # 5500 reachable on the new grid
    assert wb_gains(K_DEFAULT, 0) == pytest.approx(np.ones(3), abs=1e-12)
    img = _gradient()
    out = render(linearise(img), DEFAULT_EDITS)
    assert out.dtype == np.uint8
    diff = out.astype(np.int32) - img.astype(np.int32)
    assert np.max(np.abs(diff)) <= 1  # <= 1 LSB per channel
    assert abs(float(diff.mean())) < 0.01  # no systematic bias


# ---------------------------------------------------------------- exposure


def test_exposure_linear_buffer_and_third_grid():
    gray = np.full((2, 2, 3), 0.5, dtype=np.float32)
    out = render_linear(gray, Edits(exposure_ev=1.0))
    assert np.allclose(out, 1.0, atol=1e-6)
    e = 0.0
    for _ in range(10):  # repeated +1/3 presses must never drift
        e = Edits(exposure_ev=e).with_exposure_steps(1).exposure_ev
    assert e == pytest.approx(10 / 3, abs=1e-12)
    assert Edits(exposure_ev=0.1).exposure_ev == 0.0
    assert Edits(exposure_ev=0.17).exposure_ev == 1 / 3
    for e in (0.5, 0.17, -2.9, 4.9):
        snapped = Edits(exposure_ev=e).exposure_ev
        assert abs(snapped * 3 - round(snapped * 3)) < 1e-9  # on the 1/3 grid
    assert Edits(exposure_ev=99).exposure_ev == EV_MAX
    assert Edits(exposure_ev=-99).exposure_ev == EV_MIN


# ---------------------------------------------------------------- grid


def test_grid_snaps_and_clamps_at_1750_100000():
    assert K_MIN == 1750 and K_MAX == 100000 and K_STEP == 250
    # off-grid K rounds to the 250 K anchor grid via snap-then-step
    e = Edits(wb_gain=tuple(wb_gains(1800, 0))).with_temperature_steps(0)
    assert e.temperature_k == K_MIN  # 1800 is nearer 1750 than 2000
    # steps walk the grid and clamp at both ends
    e = DEFAULT_EDITS
    for _ in range(4):
        e = e.with_temperature_steps(1)
    assert e.temperature_k == K_DEFAULT + 4 * K_STEP
    assert e.with_temperature_steps(0).temperature_k == K_DEFAULT + 4 * K_STEP
    hi = DEFAULT_EDITS
    for _ in range(500):
        hi = hi.with_temperature_steps(1)
    assert hi.temperature_k == K_MAX
    assert hi.with_temperature_steps(1).temperature_k == K_MAX  # clamped
    lo = DEFAULT_EDITS
    for _ in range(500):
        lo = lo.with_temperature_steps(-1)
    assert lo.temperature_k == K_MIN
    assert lo.with_temperature_steps(-1).temperature_k == K_MIN  # clamped


def test_tint_unchanged():
    assert (TINT_MIN, TINT_MAX, TINT_STEP) == (-300, 300, 10)
    steps = TINT_MAX // TINT_STEP + 1  # enough to reach and pass the clamp
    e = DEFAULT_EDITS
    for _ in range(steps):
        e = e.with_tint_steps(1)
    assert e.tint == TINT_MAX
    e2 = DEFAULT_EDITS
    for _ in range(steps):
        e2 = e2.with_tint_steps(-1)
    assert e2.tint == TINT_MIN
    assert DEFAULT_EDITS.with_tint_steps(-2).tint == -2 * TINT_STEP


def test_bad_gains_rejected_at_construction():
    # regression: review finding 1 - non-positive/non-finite gains raise here
    # so sidecar.load quarantines them and the readout can never crash
    for bad in [(1.0, -1.0, 1.0), (0.0, 1.0, 1.0), (1.0, float("nan"), 1.0)]:
        with pytest.raises(ValueError):
            Edits(wb_gain=bad)


# ---------------------------------------------------------------- sRGB


def test_srgb_roundtrip():
    x = np.linspace(0.0, 1.0, 513, dtype=np.float64)
    out = linear_to_srgb(srgb_to_linear(x.astype(np.float32)))
    assert np.max(np.abs(out - x)) <= 1e-4


# ---------------------------------------------------------------- WB model


def test_wb_direction_luminance_and_finiteness():
    assert wb_gains(7000, 0)[0] > wb_gains(7000, 0)[2]  # warmer: R gain up
    assert wb_gains(3000, 0)[2] > wb_gains(3000, 0)[0]  # cooler: B gain up
    assert wb_gains(5500, TINT_MAX)[1] < wb_gains(5500, TINT_MIN)[1]  # tint cuts green
    for tint in (TINT_MIN, 0, TINT_MAX):
        for k in range(K_MIN, K_MAX + 1, K_STEP):
            g = wb_gains(k, tint)
            assert np.all(np.isfinite(g)) and np.all(g > 0)
            assert abs(float(LUMA @ g) - 1.0) <= 1e-3
    # epsilon floor: blackbody RGB never zero at any grid K
    for k in range(K_MIN, K_MAX + 1, K_STEP):
        assert np.all(blackbody_rgb(k) >= 1e-6)


def test_grid_has_no_duplicate_gain_vectors():
    # plan decision 3: 1750-100000 measured 0 duplicate gain vectors
    seen = set()
    for k in range(K_MIN, K_MAX + 1, K_STEP):
        for t in range(TINT_MIN, TINT_MAX + 1, TINT_STEP):
            key = tuple(np.round(wb_gains(k, t), 9))
            assert key not in seen, f"duplicate gain vector at {k},{t}"
            seen.add(key)


# ---------------------------------------------------------------- tone LUTs


@pytest.mark.parametrize("strength", [-100, -75, -25, 0, 25, 75, 100])
def test_contrast_lut_endpoints_and_mid(strength):
    lut = contrast_lut(strength)
    assert lut.shape == (TONE_LUT_SIZE,)
    assert lut[0] == pytest.approx(0.0, abs=1e-6)
    assert lut[-1] == pytest.approx(1.0, abs=1e-6)
    mid = lut[TONE_LUT_SIZE // 2]
    assert mid == pytest.approx(0.5, abs=1e-3)
    # positive steepens the mid-tone slope, negative flattens it
    if strength > 0:
        slope = lut[TONE_LUT_SIZE // 2 + 1] - lut[TONE_LUT_SIZE // 2]
        assert slope > (contrast_lut(0)[TONE_LUT_SIZE // 2 + 1]
                        - contrast_lut(0)[TONE_LUT_SIZE // 2])
    if strength < 0:
        slope = lut[TONE_LUT_SIZE // 2 + 1] - lut[TONE_LUT_SIZE // 2]
        assert slope < (contrast_lut(0)[TONE_LUT_SIZE // 2 + 1]
                        - contrast_lut(0)[TONE_LUT_SIZE // 2])
    assert abs(CONTRAST_SLOPE_MAX) == 3.0  # constant pinned by the plan


def test_contrast_lut_monotone_at_every_strength():
    # regression: the single-blend curve folded (order-reversing) once
    # |s| > 1; the iterated matched blend must stay monotone everywhere
    for strength in range(-100, 101, 5):
        lut = contrast_lut(strength)
        assert lut[0] == pytest.approx(0.0, abs=1e-6)
        assert lut[-1] == pytest.approx(1.0, abs=1e-6)
        assert (np.diff(lut) >= -1e-7).all(), f"fold at strength {strength}"
    # the matched iterated blend keeps the single-blend mid-tone slope
    lut = contrast_lut(100)
    mid = lut[TONE_LUT_SIZE // 2 + 1] - lut[TONE_LUT_SIZE // 2]
    assert mid == pytest.approx(
        (1.0 + 0.5 * CONTRAST_SLOPE_MAX) / (TONE_LUT_SIZE - 1), rel=0.02
    )
    # flattening clamps at s = -2: mid-tone slope 0, still monotone
    lut = contrast_lut(-100)
    assert abs(lut[TONE_LUT_SIZE // 2 + 1] - lut[TONE_LUT_SIZE // 2]) < 1e-6


def test_pure_black_and_white_survive_every_contrast_strength():
    for strength in range(-100, 101, 25):
        lin = linearise(
            np.array([[[0, 0, 0]], [[255, 255, 255]]], dtype=np.uint8)
        )
        out = render(lin, Edits(contrast=strength))
        assert out[0, 0].tolist() == [0, 0, 0]
        assert out[1, 0].tolist() == [255, 255, 255]
    # and the shadows stage leaves pure black/white untouched too
    for strength in range(-100, 101, 25):
        lin = linearise(np.array([[[0, 0, 0]], [[255, 255, 255]]], dtype=np.uint8))
        out = render(lin, Edits(shadows=strength))
        assert out[0, 0].tolist() == [0, 0, 0]
        assert out[1, 0].tolist() == [255, 255, 255]


def test_shadows_lift_and_deepen_direction():
    lin = linearise(np.full((1, 1, 3), 64, dtype=np.uint8))  # dark grey
    base = render(lin, Edits())[0, 0].astype(np.int32)
    lifted = render(lin, Edits(shadows=100))[0, 0].astype(np.int32)
    deepened = render(lin, Edits(shadows=-100))[0, 0].astype(np.int32)
    assert lifted[0] > base[0]
    assert deepened[0] < base[0]


# ---------------------------------------------------------------- inversion


def test_invert_of_on_grid_gains_returns_original_pair():
    for k, t in [(1750, 0), (5500, 0), (4500, 40), (100000, -150), (30000, 150)]:
        assert invert_gains(tuple(wb_gains(k, t))) == (k, t)


def test_invert_off_manifold_leaves_input_unchanged_and_within_one_step():
    k0, t0 = 6000, 40
    rng = np.random.default_rng(7)
    for _ in range(20):
        g0 = wb_gains(k0, t0)
        # off-manifold but small: a tint step moves green by 2%, so 0.5%
        # noise cannot push the nearest grid point past one step.
        perturbed = g0 * (1.0 + rng.normal(0.0, 0.005, size=3))
        before = perturbed.copy()
        k, t = invert_gains(perturbed)
        assert np.array_equal(perturbed, before)  # input untouched (decision 2)
        assert abs(k - k0) <= K_STEP
        assert abs(t - t0) <= TINT_STEP


def test_invert_cost_under_5ms_on_full_grid():
    _ = invert_gains(tuple(wb_gains(5500, 0)))  # warm the grid cache
    g = tuple(wb_gains(20000, -30))
    n = 200
    start = time.perf_counter()
    for _ in range(n):
        invert_gains(g)
    elapsed = time.perf_counter() - start
    # note: lru_cache would mask the cost, so measure uncached calls
    per_call = elapsed / n
    assert per_call < 5e-3, f"inversion took {per_call * 1e3:.2f} ms per call"
    # bypass the memo cache to measure the raw vectorised nearest-neighbour pass
    log_g = np.log(np.asarray(g, dtype=np.float64))
    from shutterbox.pipeline import _grid_log_gains

    log_gains, ks, ts = _grid_log_gains()
    n_k = len(range(K_MIN, K_MAX + 1, K_STEP))
    n_t = len(range(TINT_MIN, TINT_MAX + 1, TINT_STEP))
    assert log_gains.shape == (n_k * n_t, 3)
    start = time.perf_counter()
    for _ in range(n):
        err = np.sum((log_gains - log_g) ** 2, axis=1)
        i = int(np.argmin(err))
    per_call = (time.perf_counter() - start) / n
    assert per_call < 5e-3, f"raw pass took {per_call * 1e3:.2f} ms"
    assert (int(ks[i]), int(ts[i])) == invert_gains(tuple(g))


def test_gains_from_mean_and_deviation():
    mean = np.array([1.4, 1.0, 0.7])
    g = gains_from_mean(mean)
    assert np.all(g > 0)
    assert abs(float(LUMA @ g) - 1.0) < 1e-12
    corrected = mean * g
    assert np.allclose(corrected / corrected.max(), [1, 1, 1], atol=1e-9)
    assert gains_from_mean(np.array([0.0, 1.0, 1.0])) is None
    assert gains_from_mean(np.array([1.0, np.nan, 1.0])) is None
    assert deviation_from_neutral(np.array([1.0, 1.0, 1.0])) == 0.0
    assert deviation_from_neutral(np.array([1.05, 1.0, 0.95])) > 0.0


# ---------------------------------------------------------------- loading


def test_load_jpeg_bakes_orientation(tmp_path):
    im = Image.new("RGB", (4, 2), (10, 20, 30))
    exif = Image.Exif()
    exif[274] = 6  # Rotate 90 CW
    buf = io.BytesIO()
    im.save(buf, format="JPEG", exif=exif)
    p = tmp_path / "rot.jpg"
    p.write_bytes(buf.getvalue())
    arr = load_jpeg(p)
    assert arr.shape == (4, 2, 3)  # transposed: width/height swapped

# ---------------------------------------------------------------- saturation


def _linear_ramp(w: int = 64, h: int = 32) -> np.ndarray:
    x = np.linspace(0.0, 1.0, w, dtype=np.float32)
    row = np.tile(x, (h, 1))
    return np.stack([row, (row * 0.5) % 1.0, (row * 0.25) % 1.0], -1).astype(
        np.float32
    )


def test_identity_render_matches_oetf_reference():
    # every edit stage short-circuits at identity, so an all-default render
    # must be bit-identical to the bare linear->sRGB conversion
    import shutterbox.pipeline as pipeline

    lin = _linear_ramp()
    code = np.clip(lin * 65535.0 + 0.5, 0, 65535).astype(np.uint16)
    assert np.array_equal(render(lin, Edits()), pipeline._OETF_U8[code])


def test_identity_edits_skip_optional_stages(monkeypatch):
    import shutterbox.pipeline as pipeline

    calls = {"sat": 0, "shadows": 0}
    real_sat = pipeline._saturate_u8
    real_shadows = pipeline._shadows_gain_u16

    def sat(x, strength):
        calls["sat"] += 1
        return real_sat(x, strength)

    def shadows(strength):
        calls["shadows"] += 1
        return real_shadows(strength)

    monkeypatch.setattr(pipeline, "_saturate_u8", sat)
    monkeypatch.setattr(pipeline, "_shadows_gain_u16", shadows)
    lin = _linear_ramp()
    render(lin, Edits())
    assert calls == {"sat": 0, "shadows": 0}
    render(lin, Edits(saturation=50))
    assert calls["sat"] == 1
    render(lin, Edits(shadows=50))
    assert calls["shadows"] == 1


def test_render_linear_identity_returns_input_untouched():
    lin = _linear_ramp()
    assert render_linear(lin, Edits()) is lin


def test_render_always_returns_uint8():
    # regression: the shadows branch used to drop the uint8 cast the old
    # final astype provided, leaking float into every uint8 consumer
    lin = _linear_ramp()
    for edits in (
        Edits(),
        Edits(shadows=50),
        Edits(saturation=50),
        Edits(shadows=-50, saturation=50, contrast=20),
    ):
        assert render(lin, edits).dtype == np.uint8, edits


def test_saturation_steps_snap_and_clamp():
    assert Edits(saturation=500).saturation == 100
    assert Edits(saturation=100).with_saturation_steps(5).saturation == 100
    assert Edits(saturation=-100).with_saturation_steps(-5).saturation == -100


def test_saturation_grayscale_double_and_monotonic():
    import shutterbox.pipeline as pipeline

    x = np.array([[[200, 100, 50]]], dtype=np.uint8)
    gray = pipeline._saturate_u8(x, -100)
    assert gray[0, 0, 0] == gray[0, 0, 1] == gray[0, 0, 2]

    def spread(arr):
        c = arr[0, 0].astype(np.int32)
        return int(c.max() - c.min())

    assert spread(pipeline._saturate_u8(x, 100)) > spread(x)
    mono = [spread(pipeline._saturate_u8(x, s)) for s in (-100, -50, 0, 50, 100)]
    assert mono == sorted(mono)
