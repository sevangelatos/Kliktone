"""Pure image pipeline: edits model (v2), sRGB linear light, WB model, render.

No Qt imports here. Image buffers are numpy arrays; coefficient maths is
float64, per-pixel work is float32 (see plan: "sRGB EOTF/OETF vectorised in
numpy float32").

Edits v2 (plan Rev 5 decision 1): the stored white balance is a per-channel
linear gain vector (luminance 1), the source of truth. K/tint are display
only: the toolbar readout derives a (K, tint) pair from the stored gains by
least-squares inversion over the grid (decision 2). Contrast and shadows are
tone LUTs applied after the OETF, in sRGB space (decisions 4-5).
"""

from __future__ import annotations

import dataclasses
import functools
import math
from pathlib import Path

import numpy as np

# --------------------------------------------------------------------------
# Ranges and steps (plan: Rev 5 decisions 3, 4)
# --------------------------------------------------------------------------
EV_MIN, EV_MAX = -5.0, 5.0
EV_STEP = 1.0 / 3.0
# Grid floor 1750 K: the Kim-et-al planck model is valid from 1667 K and a
# 500 K floor folds the log-gain manifold three times (at K = 1000, 1250,
# 1750); 1750-100000 measured 0 fold-backs and 0 duplicate gain vectors
# (394 points). The ceiling extrapolates tamed and monotonic.
K_MIN, K_MAX, K_STEP = 1750, 100000, 250
# 5500 K is on the 250 K grid anchored at 1750 ((5500-1750) % 250 == 0);
# wb_gains(K_DEFAULT, 0) == 1 exactly.
K_DEFAULT = 5500
TINT_MIN, TINT_MAX, TINT_STEP = -150, 150, 10
# Tint acts as a green-channel gain: 1 - TINT_GREEN_SCALE * tint.
# tint > 0 = magenta (green cut), tint < 0 = green (plan: WB direction).
TINT_GREEN_SCALE = 0.002

# Tone-curve shape constants (plan: decision 22, named and tunable).
CONTRAST_SLOPE_MAX = 3.0  # slope parameter s on the S-curve, at strength 100
SHADOWS_MASK_EXP = 2  # darks mask weight = (1 - lum)^p
SHADOWS_GAIN_MAX = 1.0  # max relative lift at pure darks, at strength 100
TONE_LUT_SIZE = 4096
CONTRAST_STEP = 5  # slider/keyboard step per press
SHADOWS_STEP = 10
SATURATION_STEP = 10

STRENGTH_MIN, STRENGTH_MAX = -100, 100

_SRGB_LUMA = np.array([0.2126, 0.7152, 0.0722], dtype=np.float64)

# Blackbody RGB is clipped to this floor before being used as a divisor
# (plan: "clip blackbody RGB at >=1e-6 before dividing"); out-of-gamut
# blackbody colours at the ends of the K range produce zero channels.
_BB_EPS = 1e-6


# --------------------------------------------------------------------------
# Snapping
# --------------------------------------------------------------------------
def _snap_ev(ev: float) -> float:
    """Clamp to range and snap to the 1/3-stop grid (round(ev*3)/3)."""
    ev = min(max(float(ev), EV_MIN), EV_MAX)
    return round(ev * 3.0) / 3.0


def _snap_k(k: float) -> int:
    k = min(max(float(k), K_MIN), K_MAX)
    return K_MIN + int(round((k - K_MIN) / K_STEP)) * K_STEP


def _snap_tint(t: float) -> int:
    t = min(max(float(t), TINT_MIN), TINT_MAX)
    return int(round(t / TINT_STEP)) * TINT_STEP


def _snap_strength(s: float) -> int:
    return int(min(max(int(round(s)), STRENGTH_MIN), STRENGTH_MAX))


# --------------------------------------------------------------------------
# Edits (v2)
# --------------------------------------------------------------------------
IDENTITY_GAIN = (1.0, 1.0, 1.0)


@dataclasses.dataclass(frozen=True)
class Edits:
    """The stored edit state. Gains are the source of truth; K/tint are derived.

    Instances are always on-grid for K/tint after a slider step (snap-then-
    step, decision 6) but gains may be off-manifold when set by the picker or
    auto-WB (decision 6 allows exact off-grid gains).
    """

    exposure_ev: float = 0.0
    wb_gain: tuple[float, float, float] = IDENTITY_GAIN
    contrast: int = 0
    shadows: int = 0
    saturation: int = 0
    protect_knee: float | None = None  # highlight protection knee (plan D12)

    def __post_init__(self) -> None:
        object.__setattr__(self, "exposure_ev", _snap_ev(self.exposure_ev))
        object.__setattr__(
            self,
            "wb_gain",
            (
                float(self.wb_gain[0]),
                float(self.wb_gain[1]),
                float(self.wb_gain[2]),
            ),
        )
        if not all(
            math.isfinite(v) and v > 0.0 for v in self.wb_gain
        ):  # reject garbage gains at the boundary so sidecar.load quarantines
            raise ValueError("wb_gain must be three finite positive values")
        object.__setattr__(self, "contrast", _snap_strength(self.contrast))
        object.__setattr__(self, "shadows", _snap_strength(self.shadows))
        object.__setattr__(self, "saturation", _snap_strength(self.saturation))
        if self.protect_knee is not None:
            knee = float(self.protect_knee)
            if not math.isfinite(knee) or not 0.0 < knee < 1.0:
                raise ValueError("protect_knee must be in the open interval (0, 1)")
            object.__setattr__(self, "protect_knee", knee)

    def to_dict(self) -> dict:
        d = {
            "exposure_ev": self.exposure_ev,
            "wb_gain": [self.wb_gain[0], self.wb_gain[1], self.wb_gain[2]],
            "contrast": self.contrast,
            "shadows": self.shadows,
            "saturation": self.saturation,
        }
        if self.protect_knee is not None:
            d["protect_knee"] = self.protect_knee  # omitted when off (plan D12)
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Edits":
        """Unknown keys are ignored; missing keys fall back to defaults."""
        gain = d.get("wb_gain", IDENTITY_GAIN)
        if not isinstance(gain, (list, tuple)) or len(gain) != 3:
            raise ValueError("wb_gain must be three numbers")
        return cls(
            exposure_ev=float(d.get("exposure_ev", 0.0)),
            wb_gain=(float(gain[0]), float(gain[1]), float(gain[2])),
            contrast=int(d.get("contrast", 0)),
            shadows=int(d.get("shadows", 0)),
            saturation=int(d.get("saturation", 0)),
            protect_knee=(
                float(d["protect_knee"])
                if d.get("protect_knee") is not None
                else None
            ),
        )

    # -- display-only WB pair (decision 2) ---------------------------------
    @property
    def temperature_k(self) -> int:
        """Nearest manifold K for the stored gains; never stored."""
        return _invert_cached(self.wb_gain)[0]

    @property
    def tint(self) -> int:
        """Nearest manifold tint for the stored gains; never stored."""
        return _invert_cached(self.wb_gain)[1]

    # -- steps -------------------------------------------------------------
    def with_exposure_steps(self, n: int) -> "Edits":
        return dataclasses.replace(
            self, exposure_ev=_snap_ev(self.exposure_ev + n * EV_STEP)
        )

    def with_temperature_steps(self, n: int) -> "Edits":
        """Snap-then-step (decision 6): snap gains to the grid, then step K."""
        k, t = invert_gains(self.wb_gain)
        k = _snap_k(k + n * K_STEP)
        return dataclasses.replace(self, wb_gain=tuple(wb_gains(k, t)))

    def with_tint_steps(self, n: int) -> "Edits":
        """Snap-then-step (decision 6): snap gains to the grid, then step tint."""
        k, t = invert_gains(self.wb_gain)
        t = _snap_tint(t + n * TINT_STEP)
        return dataclasses.replace(self, wb_gain=tuple(wb_gains(k, t)))

    def with_contrast_steps(self, n: int) -> "Edits":
        return dataclasses.replace(
            self, contrast=_snap_strength(self.contrast + n * CONTRAST_STEP)
        )

    def with_shadows_steps(self, n: int) -> "Edits":
        return dataclasses.replace(
            self, shadows=_snap_strength(self.shadows + n * SHADOWS_STEP)
        )

    def with_saturation_steps(self, n: int) -> "Edits":
        return dataclasses.replace(
            self, saturation=_snap_strength(self.saturation + n * SATURATION_STEP)
        )

    def is_default(self) -> bool:
        return self == DEFAULT_EDITS


DEFAULT_EDITS = Edits()
PROTECT_KNEE = 0.75  # plan A1: the highlight knee in linear light


def protect_curve(lin: np.ndarray, g: np.ndarray, knee: float) -> np.ndarray:
    """Highlight-only exposure reshape with pinned endpoints (plan D11/A1).

    ``lin`` is (h, w, 3) linear light, ``g`` the per-channel gain. Below the
    knee the multiply is unchanged; above it a +gain compresses the slope
    (roll-off, no flat clip) and a -gain expands it (highlights decompress,
    pure white stays pure white). Per channel, endpoints pinned at (0, 0)
    and (1, 1).
    """
    x = np.asarray(lin, dtype=np.float32)
    g = np.asarray(g, dtype=np.float32)
    k = float(knee)
    out = np.empty_like(x)
    for c in range(3):
        gc = float(g[c])
        xc = x[..., c]
        if gc > 1.0:
            x0 = k / gc
            below = xc <= x0
            out[..., c] = np.where(
                below,
                xc * gc,
                k + (1.0 - k) * (xc - x0) / (1.0 - x0),
            )
        elif gc < 1.0:
            below = xc <= k
            e = 1.0 / gc
            u = (1.0 - xc) / (1.0 - k)
            out[..., c] = np.where(
                below,
                xc * gc,
                1.0 - (1.0 - k * gc) * u**e,
            )
        else:
            out[..., c] = xc
    return np.clip(out, 0.0, None).astype(np.float32)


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


# Rev 6 decision 3: the transfer functions become tables. linearise input is
# uint8 by construction, so its pow collapses into a 256-entry gather; the
# OETF quantises the linear value to 16 bits and lerps between adjacent
# table nodes (node values are the exact power-law output, interpolation
# error ~1e-7, far below half an LSB).
_LINEARISE_LUT = srgb_to_linear(np.arange(256, dtype=np.float32) / 255.0)
_OETF_TABLE = linear_to_srgb(np.arange(65536, dtype=np.float32) / 65535.0)
_OETF_U8 = np.clip(np.round(_OETF_TABLE * 255.0), 0, 255).astype(np.uint8)


def linear_to_srgb_fast(linear) -> np.ndarray:
    """linear_to_srgb via the uint16 table + lerp (float32 in and out)."""
    q = np.clip(np.asarray(linear, dtype=np.float32) * 65535.0, 0.0, 65535.0)
    i0 = q.astype(np.uint32)  # q >= 0, so truncation is floor
    f = q - i0.astype(np.float32)
    a = _OETF_TABLE[i0]
    b = _OETF_TABLE[np.minimum(i0 + 1, 65535)]
    return a + (b - a) * f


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

    g(T) = B(5500) / B(T) per channel (higher K = warmer correction), tint
    scales the green channel, then the whole vector is renormalised so
    WB/tint never change brightness (exposure is the only brightness
    control).
    """
    base = blackbody_rgb(K_DEFAULT) / blackbody_rgb(temperature_k)
    g = base * np.array([1.0, 1.0 - TINT_GREEN_SCALE * tint, 1.0])
    lum = float(_SRGB_LUMA @ g)
    return g / lum


def render_linear(linear_rgb: np.ndarray, edits: Edits) -> np.ndarray:
    """Apply stored WB gains and exposure in linear light; float32 linear."""
    lin = np.asarray(linear_rgb, dtype=np.float32)
    if (
        edits.wb_gain == IDENTITY_GAIN
        and edits.exposure_ev == 0.0
        and edits.protect_knee is None
    ):
        return lin  # identity stage: no multiply (linear input is non-negative)
    g = np.asarray(edits.wb_gain, dtype=np.float32)
    # one broadcast multiply: the per-channel gains and the exposure scalar
    # fold into a single per-channel factor
    gexp = g * np.float32(2.0**edits.exposure_ev)
    if edits.protect_knee is not None and edits.exposure_ev != 0.0:
        return protect_curve(lin, gexp, edits.protect_knee)
    return np.clip(lin * gexp, 0.0, None).astype(np.float32)


# --------------------------------------------------------------------------
# Tone LUTs (decisions 4-5): applied after the OETF, in sRGB space
# --------------------------------------------------------------------------
@functools.lru_cache(maxsize=256)
def contrast_lut(strength: int) -> np.ndarray:
    """S-curve LUT: anchors (0,0), (0.5,0.5), (1,1) at every strength.

    f(x) = (1-w)*x + w*smoothstep(x) applied in n passes, with
    s = CONTRAST_SLOPE_MAX*strength/100 in [-3, 3]; positive steepens the
    mid-tone slope, negative flattens it, 0 is the identity. A single blend
    stays monotone only for s <= 1 (positive) / s >= -2 (negative), so
    steeper positive strengths split into n = ceil(s) passes of matched
    weight w = 2*((1+0.5*s)**(1/n) - 1): (1+0.5*w)**n == 1+0.5*s keeps the
    single-blend mid-tone slope while every pass stays monotone. Flattening
    clamps at s = -2 (mid-tone slope 0). smoothstep keeps both endpoints
    exact.
    """
    s = CONTRAST_SLOPE_MAX * strength / 100.0
    x = np.linspace(0.0, 1.0, TONE_LUT_SIZE, dtype=np.float64)
    if s > 1.0:
        n = math.ceil(s)
        w = 2.0 * ((1.0 + 0.5 * s) ** (1.0 / n) - 1.0)
    else:
        n, w = 1, max(s, -2.0)
    for _ in range(n):
        smooth = x * x * (3.0 - 2.0 * x)
        x = (1.0 - w) * x + w * smooth
    return x.astype(np.float32)


@functools.lru_cache(maxsize=256)
def shadows_gain_lut(strength: int) -> np.ndarray:
    """Per-luminance multiplicative gain LUT for the shadows stage.

    gain(lum) = 1 + (strength/100)*SHADOWS_GAIN_MAX*(1-lum)^SHADOWS_MASK_EXP.
    Positive lifts the darks, negative deepens them; lum 0 and lum 1 give the
    endpoints: pure black stays 0 (0 * anything) and pure white stays 1
    (gain(1) == 1), at every strength.
    """
    lum = np.linspace(0.0, 1.0, TONE_LUT_SIZE, dtype=np.float64)
    weight = (1.0 - lum) ** SHADOWS_MASK_EXP
    gain = 1.0 + (strength / 100.0) * SHADOWS_GAIN_MAX * weight
    return gain.astype(np.float32)


def _apply_lut(lut: np.ndarray, x: np.ndarray) -> np.ndarray:
    """Sample a [0,1]-indexed LUT at float32 x in [0,1] with linear interp."""
    xc = np.clip(x, 0.0, 1.0)
    pos = xc * (TONE_LUT_SIZE - 1)
    i0 = np.floor(pos).astype(np.int64)
    i1 = np.minimum(i0 + 1, TONE_LUT_SIZE - 1)
    frac = (pos - i0).astype(np.float32)
    return lut[i0] * (1.0 - frac) + lut[i1] * frac


@functools.lru_cache(maxsize=256)
def _contrast_u8(strength: int) -> np.ndarray:
    """Contrast S-curve as a 256-entry uint8->uint8 LUT (one gather per pixel).

    Sampled from the float curve at the 256 sRGB codes; nearest node keeps
    the extra quantisation under ~0.25 LSB.
    """
    base = contrast_lut(strength)
    idx = np.rint(np.arange(256) * (len(base) - 1) / 255.0).astype(np.int64)
    return np.clip(np.round(base[idx] * 255.0), 0, 255).astype(np.uint8)


@functools.lru_cache(maxsize=256)
def _oetf_contrast_u8(strength: int) -> np.ndarray:
    """OETF composed with the contrast curve: uint16 index -> uint8 code.

    One 64 KB gather replaces the OETF gather plus the contrast gather; the
    composition is exact in sRGB code space because contrast is defined on
    the uint8 codes by construction.
    """
    return _contrast_u8(strength)[_OETF_U8]


@functools.lru_cache(maxsize=256)
def _shadows_gain_u16(strength: int) -> np.ndarray:
    """Shadows gain as a 4096-entry float32 table indexed by uint16 lum.

    Nearest-node sampling of a smooth curve; 1/4096 gain steps are ~0.02% of
    luminance, invisible next to the 8-bit output quantisation.
    """
    return shadows_gain_lut(strength)


def _saturate_u8(x_u8: np.ndarray, strength: int) -> np.ndarray:
    """Saturation strength in sRGB code space after the shadows stage.

    out = luma + s*(rgb - luma) with s = 1 + strength/100: -100 is grayscale,
    +100 doubles the chroma. Cross-channel, so a per-pixel mix, not a gather;
    callers skip it at strength 0.
    """
    s = 1.0 + strength / 100.0
    a = x_u8.astype(np.float32)
    lum = a @ _SRGB_LUMA.astype(np.float32)
    out = lum[..., None] + s * (a - lum[..., None])
    return np.clip(np.rint(out), 0.0, 255.0).astype(np.uint8)


def render(linear_rgb: np.ndarray, edits: Edits) -> np.ndarray:
    """Full edit pipeline (decision 5): linearise (caller) -> WB gains +
    exposure (linear) -> OETF -> contrast LUT -> shadows LUT -> saturation ->
    uint8.

    Rev 6 decision 3: every stage is a table gather (uint16-indexed OETF +
    contrast composition, uint16-indexed shadows gain); measured ~70 ms at
    1600 px on the 16 MP probe, down from 165 ms. Every edit stage short-
    circuits at identity (gains identity and EV 0, contrast folded into the
    OETF table, shadows skipped at 0, saturation skipped at 0), so all-default
    edits pay only the linear->sRGB conversion.
    """
    lin = np.clip(
        np.asarray(render_linear(linear_rgb, edits), dtype=np.float32)
        * 65535.0
        + 0.5,
        0,
        65535,
    ).astype(np.uint16)
    x_code = _oetf_contrast_u8(edits.contrast)[lin]
    out = x_code
    if edits.shadows:
        lum = np.clip(
            x_code.astype(np.float32) @ _SRGB_LUMA.astype(np.float32), 0.0, 255.0
        )
        gain = _shadows_gain_u16(edits.shadows)[
            np.clip(np.rint(lum * (4096.0 - 1.0) / 255.0), 0, 4095).astype(np.uint16)
        ]
        out = np.clip(np.round(out * gain[..., None]), 0, 255).astype(np.uint8)
    if edits.saturation:
        out = _saturate_u8(out, edits.saturation)
    return out


def linearise(uint8_rgb: np.ndarray) -> np.ndarray:
    """uint8 sRGB -> float32 [0,1] linear (256-entry LUT, bit-exact)."""
    return _LINEARISE_LUT[np.asarray(uint8_rgb, dtype=np.uint8)]


# --------------------------------------------------------------------------
# Gains <-> manifold (decisions 2, 6)
# --------------------------------------------------------------------------
def gains_from_mean(mean) -> np.ndarray:
    """Exact per-channel inverse of a patch mean, luminance-normalised.

    Used by the picker and auto-WB to store off-grid gains exactly
    (decision 6). The input is never modified.
    """
    m = np.asarray(mean, dtype=np.float64)
    if m.shape != (3,) or not np.all(np.isfinite(m)) or np.any(m <= 0.0):
        raise ValueError("patch mean must be three finite positive values")
    req = 1.0 / m
    return req / float(_SRGB_LUMA @ req)


def deviation_from_neutral(mean) -> float:
    """Worst per-channel relative deviation from R=G=B (for the 1% test)."""
    m = float(np.asarray(mean, dtype=np.float64).mean())
    return float(np.max(np.abs(np.asarray(mean, dtype=np.float64) / m - 1.0)))


# The grid is built once, lazily: 394 K points x 31 tints = 12214 log-gain
# rows. Inversion is a vectorised nearest-neighbour pass over it (measured
# ~0.1-1 ms per call; the loop-scan it replaces cost ~50 ms).
@functools.lru_cache(maxsize=1)
def _grid_log_gains() -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    ks = np.arange(K_MIN, K_MAX + 1, K_STEP, dtype=np.int64)
    ts = np.arange(TINT_MIN, TINT_MAX + 1, TINT_STEP, dtype=np.int64)
    base = np.stack(
        [blackbody_rgb(K_DEFAULT) / blackbody_rgb(k) for k in ks]
    )  # (n_k, 3)
    green = 1.0 - TINT_GREEN_SCALE * ts.astype(np.float64)  # (n_t,)
    rows = np.empty((len(ts), len(ks), 3), dtype=np.float64)
    for i, g in enumerate(green):
        v = base * np.array([1.0, g, 1.0])
        v /= (v @ _SRGB_LUMA)[..., None]
        rows[i] = np.log(v)
    log_gains = rows.reshape(len(ks) * len(ts), 3)  # t-major: j = i_t*n_k + i_k
    kk = np.tile(ks, len(ts))
    tt = np.repeat(ts, len(ks))
    return log_gains, kk, tt


@functools.lru_cache(maxsize=4096)
def _invert_cached(gain: tuple[float, float, float]) -> tuple[int, int]:
    return invert_gains(gain)


def invert_gains(gain) -> tuple[int, int]:
    """Nearest manifold (K, tint) for a gain vector, in log-gain space.

    Display only: the input is never modified and off-manifold gains keep
    their stored value (decision 2). Returns the grid point minimising the
    squared log-gain error over the 394x31 grid.
    """
    g = np.asarray(gain, dtype=np.float64)
    if g.shape != (3,) or not np.all(np.isfinite(g)) or np.any(g <= 0.0):
        raise ValueError("gain must be three finite positive values")
    log_g = np.log(g)
    log_gains, ks, ts = _grid_log_gains()
    err = np.sum((log_gains - log_g) ** 2, axis=1)
    i = int(np.argmin(err))
    return int(ks[i]), int(ts[i])
