"""Stage 1 checks for sidecar.py (plan: Rev 5 decision 1, Stage 1 Checks)."""

from __future__ import annotations

import json

from shutterbox.pipeline import DEFAULT_EDITS, Edits, wb_gains
from shutterbox.sidecar import SIDECAR_VERSION, load, save, sidecar_path

V1_PAYLOAD = {
    "version": 1,
    "edits": {"exposure_ev": 1.0, "temperature_k": 4400, "tint": 20},
}


def test_roundtrip(tmp_path):
    jpeg = tmp_path / "photo.jpg"
    jpeg.write_bytes(b"not really a jpeg, only a path")
    edits = Edits(
        exposure_ev=2 / 3,
        wb_gain=tuple(wb_gains(6250, -40)),
        contrast=35,
        shadows=-20,
    )
    p = save(jpeg, edits)
    assert p == sidecar_path(jpeg)
    got, warn = load(jpeg)
    assert got == edits
    assert warn is None


def test_atomic_write_leaves_no_tmp_and_payload_is_flat_v2(tmp_path):
    jpeg = tmp_path / "photo.jpg"
    jpeg.write_bytes(b"x")
    save(jpeg, Edits())
    names = sorted(q.name for q in tmp_path.iterdir())
    assert names == ["photo.jpg", "photo.json"]
    payload = json.loads((tmp_path / "photo.json").read_text())
    assert payload["version"] == 2 == SIDECAR_VERSION
    assert set(payload) == {
        "version",
        "exposure_ev",
        "wb_gain",
        "contrast",
        "shadows",
        "saturation",
    }
    assert payload["wb_gain"] == [1.0, 1.0, 1.0]


def test_missing_sidecar_defaults_no_warning(tmp_path):
    jpeg = tmp_path / "photo.jpg"
    jpeg.write_bytes(b"x")
    edits, warn = load(jpeg)
    assert edits == Edits()
    assert warn is None


def test_v1_ignored_on_disk_untouched_then_overwritten(tmp_path):
    jpeg = tmp_path / "photo.jpg"
    jpeg.write_bytes(b"x")
    (tmp_path / "photo.json").write_text(json.dumps(V1_PAYLOAD))
    before = (tmp_path / "photo.json").read_bytes()

    edits, warn = load(jpeg)
    assert edits == DEFAULT_EDITS
    assert warn is None  # v1 is ignored silently, not quarantined
    assert (tmp_path / "photo.json").read_bytes() == before  # left untouched
    assert not (tmp_path / "photo.json.corrupt").exists()

    # the first new edit overwrites the path with v2
    save(jpeg, Edits(exposure_ev=1 / 3))
    payload = json.loads((tmp_path / "photo.json").read_text())
    assert payload["version"] == 2
    assert payload["exposure_ev"] == 1 / 3
    assert "temperature_k" not in payload


def test_unknown_newer_version_warns_and_defaults(tmp_path):
    jpeg = tmp_path / "photo.jpg"
    jpeg.write_bytes(b"x")
    (tmp_path / "photo.json").write_text(
        json.dumps({"version": 3, "exposure_ev": 1.0})
    )
    edits, warn = load(jpeg)
    assert edits == Edits()
    assert warn is not None and "version 3" in warn
    # file left intact (not quarantined)
    assert (tmp_path / "photo.json").exists()


def test_unknown_edits_keys_ignored(tmp_path):
    jpeg = tmp_path / "photo.jpg"
    jpeg.write_bytes(b"x")
    (tmp_path / "photo.json").write_text(
        json.dumps(
            {
                "version": 2,
                "exposure_ev": 0.0,
                "wb_gain": [1.0, 1.0, 1.0],
                "contrast": 0,
                "shadows": 0,
                "future_field": 42,
                "extra_top_level": True,
            }
        )
    )
    edits, warn = load(jpeg)
    assert edits == Edits()
    assert warn is None


def test_garbage_wb_gain_quarantined(tmp_path):
    jpeg = tmp_path / "photo.jpg"
    jpeg.write_bytes(b"x")
    (tmp_path / "photo.json").write_text(
        json.dumps({"version": 2, "wb_gain": [1.0, "abc", 1.0]})
    )
    edits, warn = load(jpeg)
    assert edits == Edits()
    assert warn is not None
    assert (tmp_path / "photo.json.corrupt").exists()


def test_negative_or_nan_gain_quarantined(tmp_path):
    # regression: review finding 1 - garbage gains must not reach the UI
    jpeg = tmp_path / "photo.jpg"
    jpeg.write_bytes(b"x")
    (tmp_path / "photo.json").write_text(
        json.dumps({"version": 2, "wb_gain": [1.0, -1.0, 1.0]})
    )
    edits, warn = load(jpeg)
    assert edits == Edits()
    assert warn is not None
    assert (tmp_path / "photo.json.corrupt").exists()

def test_saturation_roundtrip_and_legacy_default(tmp_path):
    jpeg = tmp_path / "photo.jpg"
    save(jpeg, Edits(saturation=-30))
    edits, warn = load(jpeg)
    assert edits.saturation == -30
    assert warn is None
    raw = json.loads(sidecar_path(jpeg).read_text())
    assert raw["saturation"] == -30
    # a v2 sidecar written before the key existed loads as 0
    sidecar_path(jpeg).write_text(
        json.dumps({"version": SIDECAR_VERSION, "contrast": 5})
    )
    edits, warn = load(jpeg)
    assert edits.saturation == 0
    assert edits.contrast == 5
