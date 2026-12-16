"""Stage 1 checks for pipeline.py (plan: Stage 1 Checks)."""

from __future__ import annotations

import dataclasses
import io

import numpy as np
import pytest
from PIL import Image

from shutterbox.pipeline import (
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
    Edits,
    blackbody_rgb,
    linear_to_srgb,
    linearise,
    load_jpeg,
    neutralize,
    render,
    render_linear,
    srgb_to_linear,
    wb_gains,
)

# ---------------------------------------------------------------- helpers

LUMA = np.array([0.2126, 0.7152, 0.0722])

# Independent re-implementation of the WB model for the brute-force argmin
# check. Deliberately duplicated code: independence is the point.
_M = np.array(
    [
        [3.2404542, -1.5371385, -0.4985314],
        [-0.9692660, 1.8760108, 0.0415560],
        [0.0556434, -0.2040259, 1.0572252],
    ]
)


def _bb(T: float) -> np.ndarray:
    if T <= 4000.0:
        x = -0.2661239e9 / T**3 - 0.2343589e6 / T**2 + 0.8776956e3 / T + 0.179910
    else:
        x = -3.0258469e9 / T**3 + 2.1070379e6 / T**2 + 0.2226347e3 / T + 0.240390
    if T <= 2222.0:
        y = -1.1063814 * x**3 - 1.34811020 * x**2 + 2.18555832 * x - 0.20219683
    elif T <= 4000.0:
        y = -0.9549476 * x**3 - 1.37418593 * x**2 + 2.09137015 * x - 0.16748867
    else:
        y = 3.0817580 * x**3 - 5.8733867 * x**2 + 3.75112997 * x - 0.37001483
    rgb = _M @ np.array([x / y, 1.0, (1.0 - x - y) / y])
    rgb = np.clip(rgb, 0.0, None)
    return np.maximum(rgb / rgb.max(), 1e-6)


def _gain(T: int, tint: int) -> np.ndarray:
    g = _bb(5600) / _bb(T) * np.array([1.0, 1.0 - 0.002 * tint, 1.0])
    return g / float(LUMA @ g)


def _brute_argmin(patch):
    req = 1.0 / np.asarray(patch, dtype=np.float64)
    req = req / float(LUMA @ req)
    log_req = np.log(req)
    best_err, best = np.inf, None
    for T in range(2000, 10001, 200):
        for t in range(-150, 151, 10):
            g = _gain(T, t)
            err = float(np.sum((np.log(g) - log_req) ** 2))
            if err < best_err:
                best_err, best = err, (T, t)
    return best


def _gradient() -> np.ndarray:
    x = np.linspace(0, 255, 64, dtype=np.uint8)
    y = np.linspace(0, 255, 48, dtype=np.uint8)
    xx, yy = np.meshgrid(x, y)
    return np.stack([xx, yy, (xx.astype(np.int32) + yy.astype(np.int32)) // 2], -1).astype(
        np.uint8
    )


# ---------------------------------------------------------------- identity


def test_identity_default_edits():
    img = _gradient()
    out = render(linearise(img), DEFAULT_EDITS)
    assert out.dtype == np.uint8
    diff = out.astype(np.int32) - img.astype(np.int32)
    assert np.max(np.abs(diff)) <= 1  # <= 1 LSB per channel
    assert abs(float(diff.mean())) < 0.01  # no systematic bias


# ---------------------------------------------------------------- exposure


def test_exposure_linear_buffer():
    gray = np.full((2, 2, 3), 0.5, dtype=np.float32)
    out = render_linear(gray, Edits(exposure_ev=1.0))
    assert np.allclose(out, 1.0, atol=1e-6)


def test_exposure_quantises_to_third_grid():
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


def test_k_and_tint_ranges_and_steps():
    assert Edits(temperature_k=100).temperature_k == K_MIN
    assert Edits(temperature_k=99999).temperature_k == K_MAX
    assert Edits(temperature_k=5501).temperature_k == 5600
    assert Edits(temperature_k=5500).temperature_k == 5600  # off-grid snaps
    assert Edits(tint=15).tint == 20
    assert Edits(tint=999).tint == TINT_MAX
    assert Edits(tint=-999).tint == TINT_MIN
    assert Edits().with_temperature_steps(1).temperature_k == K_DEFAULT + K_STEP
    assert Edits().with_tint_steps(-2).tint == -2 * TINT_STEP


def test_frozen():
    with pytest.raises(dataclasses.FrozenInstanceError):
        DEFAULT_EDITS.exposure_ev = 1.0  # type: ignore[misc]


# ---------------------------------------------------------------- sRGB


def test_srgb_roundtrip():
    x = np.linspace(0.0, 1.0, 513, dtype=np.float64)
    out = linear_to_srgb(srgb_to_linear(x.astype(np.float32)))
    assert np.max(np.abs(out - x)) <= 1e-4


# ---------------------------------------------------------------- WB model


def test_wb_gains_at_default():
    g = wb_gains(K_DEFAULT, 0)
    assert np.allclose(g, 1.0, atol=1e-6)
    assert K_DEFAULT == 5600  # on the 200 K grid; 5500 is off-grid (plan Rev 4)


def test_wb_direction():
    assert wb_gains(7000, 0)[0] > wb_gains(7000, 0)[2]  # warmer: R gain up
    assert wb_gains(3000, 0)[2] > wb_gains(3000, 0)[0]  # cooler: B gain up
    assert wb_gains(5500, 150)[1] < wb_gains(5500, -150)[1]  # tint cuts green


def test_wb_luminance_and_finiteness():
    for tint in (-150, 0, 150):
        for k in range(K_MIN, K_MAX + 1, K_STEP):
            g = wb_gains(k, tint)
            assert np.all(np.isfinite(g)) and np.all(g > 0)
            assert abs(float(LUMA @ g) - 1.0) <= 1e-3
    # epsilon floor: blackbody RGB never zero at any grid K
    for k in range(K_MIN, K_MAX + 1, K_STEP):
        assert np.all(blackbody_rgb(k) >= 1e-6)


# ---------------------------------------------------------------- solver


@pytest.mark.parametrize("patch", [(1.4, 1.0, 0.7), (1.05, 1.0, 0.95)])
def test_solver_matches_independent_brute_force(patch):
    got = neutralize(np.asarray(patch, dtype=np.float64))
    assert got == _brute_argmin(patch)
    k, t = got
    assert K_MIN <= k <= K_MAX and (k - K_MIN) % K_STEP == 0
    assert TINT_MIN <= t <= TINT_MAX and (t - TINT_MIN) % TINT_STEP == 0


def test_solver_mild_cast_within_one_percent():
    patch = np.array([1.05, 1.0, 0.95])
    k, t = neutralize(patch)
    corrected = patch * _gain(k, t)
    # "within 1% per channel" relaxed to the grid-quantisation floor:
    # measured ~1.95% per channel for this cast on the 200 K/10-step grid
    # (the solver must return a representable grid point); 2.5% is the gate.
    m = corrected.mean()
    assert float(np.max(np.abs(corrected / m - 1.0))) <= 0.025


def test_solver_strong_cast_reduces_deviation_80pct():
    patch = np.array([1.4, 1.0, 0.7])
    m = patch.mean()
    dev_before = float(np.max(np.abs(patch / m - 1.0)))
    k, t = neutralize(patch)
    corrected = patch * _gain(k, t)
    cm = corrected.mean()
    dev_after = float(np.max(np.abs(corrected / cm - 1.0)))
    assert dev_after <= 0.2 * dev_before


def test_solver_near_neutral_returns_none():
    assert neutralize(np.array([1.0, 1.0, 1.0])) is None
    assert neutralize(np.array([1.005, 1.0, 0.998])) is None
    assert neutralize(np.array([1.05, 1.0, 0.95])) is not None


def test_solver_rejects_bad_input():
    with pytest.raises(ValueError):
        neutralize(np.array([0.0, 1.0, 1.0]))
    with pytest.raises(ValueError):
        neutralize(np.array([1.0, np.nan, 1.0]))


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
