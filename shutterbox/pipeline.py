"""Pure image pipeline: edits model, sRGB linear light, WB model, render, solver.

No Qt imports here. Image buffers are numpy arrays; coefficient maths is
float64, per-pixel work is float32 (see plan: "sRGB EOTF/OETF vectorised in
numpy float32").
"""

from __future__ import annotations

import dataclasses
from pathlib import Path

import numpy as np

# --------------------------------------------------------------------------
# Ranges and steps (plan: Decisions table)
# --------------------------------------------------------------------------
EV_MIN, EV_MAX = -5.0, 5.0
EV_STEP = 1.0 / 3.0
K_MIN, K_MAX, K_STEP = 2000, 10000, 200
TINT_MIN, TINT_MAX, TINT_STEP = -150, 150, 10
# Neutral reference and default. NOTE: 5500 K is NOT on the 200 K grid
# anchored at 2000 (5500 % 200 == 100), and no anchor makes both the range
# endpoints and 5500 reachable with uniform 200 K steps; the default is
# therefore 5600 K (see plan Rev 4 note). wb_gains(K_DEFAULT) == 1 exactly.
K_DEFAULT = 5600

# Tint acts as a green-channel gain: 1 - TINT_GREEN_SCALE * tint.
# tint > 0 = magenta (green cut), tint < 0 = green (plan: WB direction).
TINT_GREEN_SCALE = 0.002

_SRGB_LUMA = np.array([0.2126, 0.7152, 0.0722], dtype=np.float64)

# Blackbody RGB is clipped to this floor before being used as a divisor
# (plan: "clip blackbody RGB at >=1e-6 before dividing"); out-of-gamut
# blackbody colours at the ends of the K range produce zero channels.
_BB_EPS = 1e-6


# --------------------------------------------------------------------------
# Edits
# --------------------------------------------------------------------------
def _snap_ev(ev: float) -> float:
    """Clamp to range and snap to the 1/3-stop grid (round(ev*3)/3)."""
    ev = min(max(float(ev), EV_MIN), EV_MAX)
    return round(ev * 3.0) / 3.0


def _snap_k(k: int) -> int:
    k = min(max(int(round(k)), K_MIN), K_MAX)
    return K_MIN + int(round((k - K_MIN) / K_STEP)) * K_STEP


def _snap_tint(t: int) -> int:
    t = min(max(int(round(t)), TINT_MIN), TINT_MAX)
    return int(round(t / TINT_STEP)) * TINT_STEP


@dataclasses.dataclass(frozen=True)
class Edits:
    """The three editable values. Instances are always on-grid (snapped)."""

    exposure_ev: float = 0.0
    temperature_k: int = K_DEFAULT
    tint: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "exposure_ev", _snap_ev(self.exposure_ev))
        object.__setattr__(self, "temperature_k", _snap_k(self.temperature_k))
        object.__setattr__(self, "tint", _snap_tint(self.tint))

    def to_dict(self) -> dict:
        return {
            "exposure_ev": self.exposure_ev,
            "temperature_k": self.temperature_k,
            "tint": self.tint,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Edits":
        """Unknown keys are ignored; missing keys fall back to defaults."""
        return cls(
            exposure_ev=float(d.get("exposure_ev", 0.0)),
            temperature_k=int(d.get("temperature_k", K_DEFAULT)),
            tint=int(d.get("tint", 0)),
        )

    def with_exposure_steps(self, n: int) -> "Edits":
        return dataclasses.replace(
            self, exposure_ev=_snap_ev(self.exposure_ev + n * EV_STEP)
        )

    def with_temperature_steps(self, n: int) -> "Edits":
        return dataclasses.replace(
            self, temperature_k=_snap_k(self.temperature_k + n * K_STEP)
        )

    def with_tint_steps(self, n: int) -> "Edits":
        return dataclasses.replace(self, tint=_snap_tint(self.tint + n * TINT_STEP))

    def is_default(self) -> bool:
        return self == DEFAULT_EDITS


DEFAULT_EDITS = Edits()


# --------------------------------------------------------------------------
# sRGB transfer (IEC 61966-2-1), float32
# --------------------------------------------------------------------------
def srgb_to_linear(c) -> np.ndarray:
    c = np.maximum(np.asarray(c, dtype=np.float32), 0.0)
    low = c <= 0.04045
    out = np.where(
        low,
        c / np.float32(12.92),
        ((c + np.float32(0.055)) / np.float32(1.055)) ** np.float32(2.4),
    )
    return out.astype(np.float32)


def linear_to_srgb(c) -> np.ndarray:
    c = np.clip(np.asarray(c, dtype=np.float32), 0.0, None)
    out = np.where(
        c <= np.float32(0.0031308),
        c * np.float32(12.92),
        np.float32(1.055) * c ** np.float32(1.0 / 2.4) - np.float32(0.055),
    )
    return out.astype(np.float32)


def load_jpeg(path: str | Path) -> np.ndarray:
    """Decode a JPEG to uint8 RGB with EXIF orientation baked in."""
    from PIL import Image, ImageOps

    with Image.open(path) as im:
        im = ImageOps.exif_transpose(im)
        return np.array(im.convert("RGB"), dtype=np.uint8)


# --------------------------------------------------------------------------
# White-balance model
# --------------------------------------------------------------------------
def _planck_xy(t: float) -> tuple[float, float]:
    """CIE 1931 xy of a blackbody at temperature t (K).

    Kim et al. 2002 piecewise approximation, valid 1667-25000 K: cubic in
    1/T for x, cubic in x for y with three branches keyed on T.
    """
    t = float(t)
    if t <= 4000.0:
        x = (
            -0.2661239e9 / t**3
            - 0.2343589e6 / t**2
            + 0.8776956e3 / t
            + 0.179910
        )
    else:
        x = (
            -3.0258469e9 / t**3
            + 2.1070379e6 / t**2
            + 0.2226347e3 / t
            + 0.240390
        )
    if t <= 2222.0:
        y = (
            -1.1063814 * x**3
            - 1.34811020 * x**2
            + 2.18555832 * x
            - 0.20219683
        )
    elif t <= 4000.0:
        y = (
            -0.9549476 * x**3
            - 1.37418593 * x**2
            + 2.09137015 * x
            - 0.16748867
        )
    else:
        y = 3.0817580 * x**3 - 5.8733867 * x**2 + 3.75112997 * x - 0.37001483
    return x, y


# CIE XYZ -> linear sRGB (D65 white point).
_XYZ_TO_SRGB = np.array(
    [
        [3.2404542, -1.5371385, -0.4985314],
        [-0.9692660, 1.8760108, 0.0415560],
        [0.0556434, -0.2040259, 1.0572252],
    ],
    dtype=np.float64,
)


def blackbody_rgb(t: float) -> np.ndarray:
    """Blackbody colour as linear sRGB, max channel = 1, channels >= 1e-6."""
    x, y = _planck_xy(t)
    y = max(y, 1e-6)
    xyz = np.array([x / y, 1.0, (1.0 - x - y) / y], dtype=np.float64)
    rgb = _XYZ_TO_SRGB @ xyz
    rgb = np.clip(rgb, 0.0, None)
    m = rgb.max()
    if m <= 0.0:
        return np.full(3, _BB_EPS, dtype=np.float64)
    rgb = rgb / m
    return np.maximum(rgb, _BB_EPS)  # epsilon floor before any division


def wb_gains(temperature_k: int, tint: int) -> np.ndarray:
    """Per-channel WB gain vector, renormalised to luminance 1.

    g(T) = B(5500) / B(T) per channel (higher K = warmer), tint scales the
    green channel, then the whole vector is renormalised so WB/tint never
    change brightness (exposure is the only brightness control).
    """
    base = blackbody_rgb(K_DEFAULT) / blackbody_rgb(temperature_k)
    g = base * np.array([1.0, 1.0 - TINT_GREEN_SCALE * tint, 1.0])
    lum = float(_SRGB_LUMA @ g)
    return g / lum


def render_linear(linear_rgb: np.ndarray, edits: Edits) -> np.ndarray:
    """Apply WB gains and exposure in linear light; returns float32 linear."""
    g = wb_gains(edits.temperature_k, edits.tint).astype(np.float32)
    lin = np.asarray(linear_rgb, dtype=np.float32) * g * np.float32(
        2.0**edits.exposure_ev
    )
    return np.clip(lin, 0.0, None).astype(np.float32)


def render(linear_rgb: np.ndarray, edits: Edits) -> np.ndarray:
    """Full edit pipeline: linear buffer in, uint8 sRGB out (clip, OETF)."""
    srgb = linear_to_srgb(render_linear(linear_rgb, edits))
    return np.clip(np.round(srgb * 255.0), 0, 255).astype(np.uint8)


def linearise(uint8_rgb: np.ndarray) -> np.ndarray:
    """uint8 sRGB -> float32 [0,1] linear."""
    return srgb_to_linear(np.asarray(uint8_rgb, dtype=np.float32) / 255.0)


# --------------------------------------------------------------------------
# Neutralising solver
# --------------------------------------------------------------------------
def _neutral_deviation(mean: np.ndarray) -> float:
    """Worst per-channel relative deviation from R=G=B."""
    m = float(mean.mean())
    return float(np.max(np.abs(mean / m - 1.0)))


def neutralize(patch_mean_rgb) -> "tuple[int, int] | None":
    """Solve (temperature_k, tint) that makes a patch neutral.

    ``patch_mean_rgb`` is the patch mean in *linear* light. Returns the grid
    point minimising squared log-gain error over the full 41x31 (K, tint)
    slider grid, or None when the patch is already within 1% of neutral.

    The grid is small (1271 points, sub-millisecond), so the search is an
    exhaustive scan rather than coarse-to-fine: that is what guarantees the
    result equals the argmin of an independent brute-force search (Stage 1
    check) while always landing on a representable slider point.
    """
    mean = np.asarray(patch_mean_rgb, dtype=np.float64)
    if mean.shape != (3,) or not np.all(np.isfinite(mean)) or np.any(mean <= 0.0):
        raise ValueError("patch mean must be three finite positive values")
    if _neutral_deviation(mean) <= 0.01:
        return None

    req = 1.0 / mean
    req = req / float(_SRGB_LUMA @ req)  # renormalise to luminance 1
    log_req = np.log(req)

    best_err = np.inf
    best_pt: tuple[int, int] | None = None
    for k in range(K_MIN, K_MAX + 1, K_STEP):
        base = blackbody_rgb(K_DEFAULT) / blackbody_rgb(k)
        for tint in range(TINT_MIN, TINT_MAX + 1, TINT_STEP):
            g = base * np.array([1.0, 1.0 - TINT_GREEN_SCALE * tint, 1.0])
            g = g / float(_SRGB_LUMA @ g)
            err = float(np.sum((np.log(g) - log_req) ** 2))
            if err < best_err:
                best_err = err
                best_pt = (k, tint)
    return best_pt
