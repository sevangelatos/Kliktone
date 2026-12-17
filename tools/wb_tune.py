"""Auto white balance tuning harness (Rev 6 decision 11).

Reads every ``*.json`` sidecar in a library directory, runs the current
``auto_wb`` on each source image and compares against the user's hand-edited
gains (the ground truth). Samples split by the sidecar:

* identity class: sidecar gains near identity — auto WB must also return
  ≈ identity, so the score is the auto gain's deviation from identity;
* corrected class: sidecar gains differ from identity — auto WB must match
  the correction, scored by ΔE (CIE76 in Lab, on a 256 px downscale of the
  corrected render) and the K/tint deltas from the gain grid inversion.

Prints one row per sample plus a per-class summary, and writes before/after
strips (source | auto | sidecar) for one representative good and bad sample
per class into ``.screenshots/``. Tuning rounds change ``auto_wb`` and re-run
this harness; each round commits with its results row appended to the plan.
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from shutterbox.auto_wb import auto_wb  # noqa: E402
from shutterbox.pipeline import (  # noqa: E402
    Edits,
    invert_gains,
    linearise,
    load_jpeg,
    render,
)
from shutterbox.sidecar import load as load_sidecar  # noqa: E402

IDENTITY_TOL = 0.02  # max |gain - 1| below this counts as an identity sidecar
DE_MATCH_GATE = 3.0  # CIE76 ΔE under this counts as "auto matched the truth"
STRIP_HEIGHT = 480  # px height of the before/after strips

# sRGB (D65) -> XYZ matrix and the D65 white point for the Lab conversion
_SRGB_TO_XYZ = np.array(
    [
        [0.4124564, 0.3575761, 0.1804375],
        [0.2126729, 0.7151522, 0.0721750],
        [0.0193339, 0.1191920, 0.9503041],
    ]
)
_WHITE = np.array([0.95047, 1.00000, 1.08883])


def lab_from_srgb_u8(arr: np.ndarray) -> np.ndarray:
    """uint8 sRGB -> CIE Lab (D65), float64, shape (h, w, 3)."""
    lin = linearise(np.asarray(arr, dtype=np.uint8)).astype(np.float64)
    xyz = lin @ _SRGB_TO_XYZ.T
    xyz = xyz / _WHITE
    eps, kap = 216.0 / 24389.0, 24389.0 / 27.0
    f = np.where(xyz > eps, np.cbrt(xyz), (kap * xyz + 16.0) / 116.0)
    l = 116.0 * f[..., 1] - 16.0
    a = 500.0 * (f[..., 0] - f[..., 1])
    b = 200.0 * (f[..., 1] - f[..., 2])
    return np.stack([l, a, b], axis=-1)


def delta_e76(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """Per-pixel CIE76 ΔE between two Lab arrays."""
    return np.sqrt(((a - b) ** 2).sum(axis=-1))


def classify(gains: np.ndarray | None) -> str:
    """identity when every gain is within IDENTITY_TOL of 1, else corrected."""
    if gains is None:
        return "corrected"
    dev = np.max(np.abs(np.asarray(gains, dtype=np.float64) - 1.0))
    return "identity" if dev < IDENTITY_TOL else "corrected"


@dataclass
class Row:
    name: str
    cls: str
    kept: int
    auto_k: int
    auto_t: int
    side_k: int
    side_t: int
    de_mean: float
    de_max: float
    auto_dev: float  # max |gain - 1| of the auto result (identity-class score)


def _down_cap(arr: np.ndarray, cap: int = 256) -> np.ndarray:
    h, w = arr.shape[:2]
    longest = max(h, w)
    if longest <= cap:
        return arr
    scale = cap / longest
    return np.array(
        Image.fromarray(arr).resize(
            (max(1, round(w * scale)), max(1, round(h * scale))), Image.BOX
        ),
        dtype=np.uint8,
    )


def _down_to_height(arr: np.ndarray, height: int) -> np.ndarray:
    """BOX-resize to ``height`` px keeping the aspect ratio."""
    scale = height / arr.shape[0]
    return np.array(
        Image.fromarray(arr).resize(
            (max(1, round(arr.shape[1] * scale)), height), Image.BOX
        ),
        dtype=np.uint8,
    )


def evaluate(src: Path, shots_dir: Path | None = None) -> Row:
    """One sample: auto WB vs the sidecar's hand-edited gains."""
    arr = load_jpeg(src)
    lin = linearise(arr)
    side_edits, _warn = load_sidecar(src)
    side_gains = np.asarray(side_edits.wb_gain, dtype=np.float64)
    auto_gains, kept = auto_wb(arr)

    if auto_gains is None:
        auto_gains = np.ones(3)
    side_k, side_t = invert_gains(side_gains)
    auto_k, auto_t = invert_gains(auto_gains)

    out_a = render(lin, Edits(wb_gain=auto_gains))
    out_b = render(lin, Edits(wb_gain=side_gains))
    lab_a = lab_from_srgb_u8(_down_cap(out_a))
    lab_b = lab_from_srgb_u8(_down_cap(out_b))
    de = delta_e76(lab_a, lab_b)

    if shots_dir is not None:
        strip = np.concatenate(
            [_down_to_height(a, STRIP_HEIGHT) for a in (arr, out_a, out_b)], axis=1
        )
        Image.fromarray(strip).save(shots_dir / f"wb-{src.stem}.png")

    return Row(
        name=src.name,
        cls=classify(side_gains),
        kept=kept,
        auto_k=auto_k,
        auto_t=auto_t,
        side_k=side_k,
        side_t=side_t,
        de_mean=float(de.mean()),
        de_max=float(de.max()),
        auto_dev=float(np.max(np.abs(auto_gains - 1.0))),
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument(
        "library",
        nargs="?",
        default=str(Path(__file__).resolve().parents[2]),
        help="directory holding the JPEGs and their *.json sidecars",
    )
    ap.add_argument(
        "--no-strips", action="store_true", help="skip writing .screenshots strips"
    )
    args = ap.parse_args(argv)

    lib = Path(args.library)
    shots = Path(__file__).resolve().parents[1] / ".screenshots"  # repo, gitignored
    shots.mkdir(exist_ok=True)
    rows: list[Row] = []
    for jpeg in sorted(lib.iterdir()):
        if not jpeg.is_file() or jpeg.suffix.lower() not in (".jpg", ".jpeg"):
            continue
        side = jpeg.with_suffix(".json")
        if not side.exists():
            continue
        strip_dir = None if args.no_strips else shots
        rows.append(evaluate(jpeg, strip_dir))

    print(
        f"{'sample':<24} {'class':<10} {'kept':>7} {'autoK':>6} {'autoT':>6} "
        f"{'sideK':>6} {'sideT':>6} {'dK':>6} {'dT':>5} {'dE mean':>8} "
        f"{'dE max':>7} {'autoDev':>8}"
    )
    for r in rows:
        print(
            f"{r.name:<24} {r.cls:<10} {r.kept:>7} {r.auto_k:>6} {r.auto_t:>6} "
            f"{r.side_k:>6} {r.side_t:>6} {r.auto_k - r.side_k:>6} "
            f"{r.auto_t - r.side_t:>5} {r.de_mean:>8.2f} {r.de_max:>7.2f} "
            f"{r.auto_dev:>8.3f}"
        )

    ident = [r for r in rows if r.cls == "identity"]
    corr = [r for r in rows if r.cls == "corrected"]
    print()
    if ident:
        print(
            f"identity class: n={len(ident)} "
            f"max auto deviation from identity={max(r.auto_dev for r in ident):.3f} "
            f"mean={np.mean([r.auto_dev for r in ident]):.3f} "
            f"(auto must stay near identity)"
        )
    if corr:
        matched = [r for r in corr if r.de_mean < DE_MATCH_GATE]
        print(
            f"corrected class: n={len(corr)} "
            f"mean dE={np.mean([r.de_mean for r in corr]):.2f} "
            f"mean |dK|={np.mean([abs(r.auto_k - r.side_k) for r in corr]):.0f} "
            f"mean |dT|={np.mean([abs(r.auto_t - r.side_t) for r in corr]):.1f} "
            f"matched (dE<{DE_MATCH_GATE})={len(matched)}/{len(corr)}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())