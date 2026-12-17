"""Per-channel RGB histogram counts for the preview overlay (plan D9)."""

from __future__ import annotations

import numpy as np

BINS = 64
MAX_SAMPLES = 50_000


def rgb_counts(frame: np.ndarray, bins: int = BINS) -> np.ndarray:
    """Bin counts per channel of a uint8 sRGB frame.

    ``frame`` is (h, w, 3). The frame is subsampled to ``MAX_SAMPLES``
    pixels so a 24 MP image costs no more than a small one. Bin i covers
    values [i*256/bins, (i+1)*256/bins); the last bin includes 255.
    Returns (3, bins) int64 in R, G, B order.
    """
    a = np.asarray(frame)
    if a.ndim != 3 or a.shape[2] != 3 or a.dtype != np.uint8:
        raise ValueError("frame must be a (h, w, 3) uint8 array")
    flat = a.reshape(-1, 3)
    if flat.shape[0] > MAX_SAMPLES:
        step = -(-flat.shape[0] // MAX_SAMPLES)
        flat = flat[::step]
    idx = (flat.astype(np.uint32) * bins) // 256
    idx = np.clip(idx, 0, bins - 1)
    counts = np.empty((3, bins), dtype=np.int64)
    for c in range(3):
        counts[c] = np.bincount(idx[:, c], minlength=bins)
    return counts