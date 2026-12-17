"""Stage 1 checks for auto_wb.py (plan: Rev 5 algorithm section, Stage 1 Checks)."""

from __future__ import annotations

import numpy as np

from shutterbox.auto_wb import DOWNSAMPLE_CAP, auto_wb
from shutterbox.pipeline import deviation_from_neutral, linearise

LUMA = np.array([0.2126, 0.7152, 0.0722])


def _frame(color: tuple[int, int, int], size=(64, 64)) -> np.ndarray:
    h, w = size
    return np.full((h, w, 3), color, dtype=np.uint8)


def _corrected_deviation(color: tuple[int, int, int], gains: np.ndarray) -> float:
    mean = linearise(np.asarray([color], dtype=np.uint8)).reshape(3).astype(np.float64)
    corrected = mean * gains
    return deviation_from_neutral(corrected)


def test_synthetic_cast_recovered_to_neutral():
    cast = (156, 120, 90)  # warm cast, all channels inside the keep window
    gains, kept = auto_wb(_frame(cast))
    assert gains is not None and kept == 64 * 64
    assert _corrected_deviation(cast, gains) < 0.01
    # gains equal the exact inverse of the cast mean, luminance-normalised
    mean = linearise(np.asarray([cast], dtype=np.uint8)).reshape(3).astype(np.float64)
    req = 1.0 / mean
    req = req / float(LUMA @ req)
    assert np.allclose(gains, req, atol=1e-6)


def test_clipped_white_and_near_black_ignored():
    base = _frame((156, 120, 90))
    g_base, _ = auto_wb(base)
    with_bad = base.copy()
    with_bad[0:20, 0:20] = (255, 255, 255)  # clipped white
    with_bad[20:40, 0:20] = (5, 5, 5)  # near black
    g_bad, kept = auto_wb(with_bad)
    assert kept == 64 * 64 - 20 * 20 - 20 * 20
    assert np.allclose(g_bad, g_base, atol=1e-9)


def test_neutral_frame_yields_identity():
    gains, kept = auto_wb(_frame((128, 128, 128)))
    assert gains is not None and kept == 64 * 64
    assert np.allclose(gains, 1.0, atol=1e-6)


def test_all_excluded_returns_none():
    gains, kept = auto_wb(_frame((255, 255, 255)))
    assert gains is None and kept == 0
    gains, kept = auto_wb(_frame((5, 5, 5)))
    assert gains is None and kept == 0


def test_downsample_cap_preserves_result_on_large_frame():
    small = _frame((156, 120, 90), size=(64, 64))
    large = np.repeat(np.repeat(small, DOWNSAMPLE_CAP * 2 // 64, axis=0), DOWNSAMPLE_CAP * 2 // 64, axis=1)
    g_small, kept_small = auto_wb(small)
    g_large, kept_large = auto_wb(large)
    # kept counts pixels in the analysis frame: the 1024x1024 source is
    # box-downsampled to the 512x512 cap, so all of its pixels survive.
    assert kept_small == 64 * 64
    assert kept_large == DOWNSAMPLE_CAP * DOWNSAMPLE_CAP
    assert np.allclose(g_large, g_small, atol=1e-3)