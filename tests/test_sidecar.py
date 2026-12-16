"""Stage 1 checks for sidecar.py."""

from __future__ import annotations

import json

from shutterbox.pipeline import Edits
from shutterbox.sidecar import load, save, sidecar_path


def test_roundtrip(tmp_path):
    jpeg = tmp_path / "photo.jpg"
    jpeg.write_bytes(b"not really a jpeg, only a path")
    edits = Edits(exposure_ev=2 / 3, temperature_k=6200, tint=-40)
    p = save(jpeg, edits)
    assert p == sidecar_path(jpeg)
    got, warn = load(jpeg)
    assert got == edits
    assert warn is None


def test_atomic_write_leaves_no_tmp(tmp_path):
    jpeg = tmp_path / "photo.jpg"
    jpeg.write_bytes(b"x")
    save(jpeg, Edits())
    names = sorted(q.name for q in tmp_path.iterdir())
    assert names == ["photo.jpg", "photo.json"]
    payload = json.loads((tmp_path / "photo.json").read_text())
    assert payload["version"] == 1
    assert set(payload["edits"]) == {"exposure_ev", "temperature_k", "tint"}


def test_missing_sidecar_defaults_no_warning(tmp_path):
    jpeg = tmp_path / "photo.jpg"
    jpeg.write_bytes(b"x")
    edits, warn = load(jpeg)
    assert edits == Edits()
    assert warn is None


def test_corrupt_sidecar_quarantined_once(tmp_path):
    jpeg = tmp_path / "photo.jpg"
    jpeg.write_bytes(b"x")
    (tmp_path / "photo.json").write_text("{not json at all")
    edits, warn = load(jpeg)
    assert edits == Edits()
    assert warn is not None and "corrupt" in warn
    assert (tmp_path / "photo.json.corrupt").exists()
    assert not (tmp_path / "photo.json").exists()
    # second load: gone, defaults, no warning
    edits, warn = load(jpeg)
    assert edits == Edits() and warn is None


def test_unknown_newer_version_warns_and_defaults(tmp_path):
    jpeg = tmp_path / "photo.jpg"
    jpeg.write_bytes(b"x")
    (tmp_path / "photo.json").write_text(
        json.dumps({"version": 2, "edits": {"exposure_ev": 1.0}})
    )
    edits, warn = load(jpeg)
    assert edits == Edits()
    assert warn is not None and "version 2" in warn
    # file left intact (not quarantined)
    assert (tmp_path / "photo.json").exists()


def test_unknown_edits_keys_ignored(tmp_path):
    jpeg = tmp_path / "photo.jpg"
    jpeg.write_bytes(b"x")
    (tmp_path / "photo.json").write_text(
        json.dumps(
            {
                "version": 1,
                "edits": {"exposure_ev": 0.0, "temperature_k": 5500, "tint": 0,
                          "future_field": 42},
                "extra_top_level": True,
            }
        )
    )
    edits, warn = load(jpeg)
    assert edits == Edits()
    assert warn is None


def test_garbage_edits_quarantined(tmp_path):
    jpeg = tmp_path / "photo.jpg"
    jpeg.write_bytes(b"x")
    (tmp_path / "photo.json").write_text(
        json.dumps({"version": 1, "edits": {"exposure_ev": "abc"}})
    )
    edits, warn = load(jpeg)
    assert edits == Edits()
    assert warn is not None
    assert (tmp_path / "photo.json.corrupt").exists()
