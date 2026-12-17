"""Auto white balance (plan Rev 6: algorithm section, decision 22 + 11).

Input: the full uint8 sRGB frame. Steps:
1. Area-average downsample to ``DOWNSAMPLE_CAP`` (long edge) with PIL BOX,
   aspect preserved; linearise the downsampled array. (Box-then-linearise
   costs ~43 ms on a 24 MP source; the exact linearise-first route costs
   ~1.1 s and is rejected; the sRGB-space averaging bias on the subset mean
   is ~0.8 %, an order of magnitude below one 250 K grid step.)
2. Drop every pixel with any channel above SAT_HI or below SAT_LO (both
   converted from the sRGB 0-255 domain to linear once).
3. Score survivors by channel spread (max-min)/mean of the linear channels
   and keep the *most neutral* ``NEUTRAL_FRACTION``: white-balancing assumes
   neutral pixels should be neutral, so the least-coloured survivors are the
   trustworthy reference. (Rev 5 kept the most-coloured tail instead; against
   the hand-edited sidecar ground truth that scored ΔE 41.5 mean on corrected
   scenes and invented casts on identity ones.)
4. Gains = per-channel inverse of the kept subset mean, luminance-normalised.

If fewer than one pixel survives: return ``(None, 0)``; the caller reports
``auto WB: no usable pixels`` and writes nothing.

Constants are named module constants, tuned by ``tools/wb_tune.py`` (Rev 6
stage 3).
"""

from __future__ import annotations

import numpy as np
from PIL import Image

from .pipeline import gains_from_mean, linearise, srgb_to_linear

SAT_HI = 210  # sRGB 0-255 domain: above this = clipped/suspect
SAT_LO = 15  # sRGB 0-255 domain: below this = crushed/suspect
DOWNSAMPLE_CAP = 512  # long edge of the analysis frame
NEUTRAL_FRACTION = 0.10  # most-neutral fraction of survivors used as reference

IDENTITY = np.ones(3, dtype=np.float64)


def _downsample_box(arr: np.ndarray, cap: int) -> np.ndarray:
    """Area-average (PIL BOX) downscale to ``cap`` on the long edge."""
    h, w = arr.shape[:2]
    longest = max(h, w)
    if longest <= cap:
        return arr
    scale = cap / longest
    new_w = max(1, round(w * scale))
    new_h = max(1, round(h * scale))
    return np.array(
        Image.fromarray(arr).resize((new_w, new_h), Image.BOX), dtype=np.uint8
    )


def auto_wb(uint8_rgb: np.ndarray) -> tuple[np.ndarray | None, int]:
    """Return ``(gains, usable_pixels)``; gains is None when nothing survives.

    ``usable_pixels`` is the count that survives the saturation/crush filter
    (the "kept-pixel count" the status message reports).
    """
    small = _downsample_box(np.asarray(uint8_rgb, dtype=np.uint8), DOWNSAMPLE_CAP)
    lin = linearise(small).astype(np.float64)
    hi = float(srgb_to_linear(np.float32(SAT_HI / 255.0)))
    lo = float(srgb_to_linear(np.float32(SAT_LO / 255.0)))

    px = lin.reshape(-1, 3)
    mask = np.all((px <= hi) & (px >= lo), axis=1)
    survivors = px[mask]
    kept = int(survivors.shape[0])
    if kept == 0:
        return None, 0

    mean = survivors.mean(axis=1)
    spread = (survivors.max(axis=1) - survivors.min(axis=1)) / mean
    n_keep = max(1, int(round(NEUTRAL_FRACTION * kept)))
    order = np.argsort(spread, kind="stable")[:n_keep]
    subset_mean = survivors[order].mean(axis=0)

    gains = gains_from_mean(subset_mean)
    return gains, kept