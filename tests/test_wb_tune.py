"""Harness invariants for tools/wb_tune.py (Rev 6 decision 11)."""

from __future__ import annotations

import numpy as np
from PIL import Image

from shutterbox.auto_wb import auto_wb
from shutterbox.pipeline import Edits, load_jpeg
from shutterbox.sidecar import save as save_sidecar
from tools.wb_tune import (
    IDENTITY_TOL,
    _down_cap,
    classify,
    delta_e76,
    evaluate,
    lab_from_srgb_u8,
)


def test_lab_neutral_gray_is_achromatic():
    lab = lab_from_srgb_u8(np.full((4, 4, 3), 128, np.uint8))
    assert np.allclose(lab[..., 1:], 0.0, atol=0.5)
    black = lab_from_srgb_u8(np.zeros((2, 2, 3), np.uint8))
    white = lab_from_srgb_u8(np.full((2, 2, 3), 255, np.uint8))
    assert black[..., 0].max() < 1.0
    assert abs(white[..., 0].mean() - 100.0) < 1.0


def test_delta_e76_zero_for_identical_and_positive_otherwise():
    lab = lab_from_srgb_u8(np.full((4, 4, 3), 128, np.uint8))
    assert np.all(delta_e76(lab, lab) == 0.0)
    other = lab_from_srgb_u8(np.full((4, 4, 3), 100, np.uint8))
    assert (delta_e76(lab, other) > 0).all()


def test_classify_threshold():
    assert classify(np.ones(3)) == "identity"
    assert classify(np.array([1 + IDENTITY_TOL - 0.001, 1.0, 1.0])) == "identity"
    assert classify(np.array([1 + IDENTITY_TOL, 1.0, 1.0])) == "corrected"
    assert classify(None) == "corrected"


def test_down_cap_preserves_aspect():
    out = _down_cap(np.zeros((64, 128, 3), np.uint8), 32)
    assert out.shape == (16, 32, 3)


def test_evaluate_identity_sample(tmp_path):
    src = tmp_path / "g.jpg"
    Image.new("RGB", (64, 48), (120, 120, 120)).save(src)
    save_sidecar(src, Edits())
    row = evaluate(src)
    assert row.cls == "identity"
    assert row.kept == 64 * 48
    assert row.auto_dev < 0.05, "auto WB must stay near identity on neutral frames"
    assert row.de_mean < 1.0


def test_evaluate_corrected_sample_matches_auto(tmp_path):
    src = tmp_path / "w.jpg"
    Image.new("RGB", (64, 48), (180, 140, 100)).save(src)  # warm cast
    gains, _ = auto_wb(load_jpeg(src))
    assert gains is not None
    save_sidecar(src, Edits(wb_gain=[float(v) for v in gains]))
    row = evaluate(src)
    assert row.cls == "corrected"
    assert row.de_mean < 0.5
    assert row.auto_dev > IDENTITY_TOL