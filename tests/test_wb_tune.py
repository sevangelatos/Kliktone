"""Harness invariants for tools/wb_tune.py (Rev 6 decision 11)."""

from __future__ import annotations

import numpy as np
from PIL import Image

from shutterbox.auto_wb import auto_wb
from shutterbox.pipeline import Edits, load_jpeg
from shutterbox.sidecar import save as save_sidecar
from tools.wb_tune import (
    IDENTITY_TOL,
    classify,
    delta_e76,
    evaluate,
    lab_from_srgb_u8,
)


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