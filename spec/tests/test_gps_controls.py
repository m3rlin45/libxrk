"""Replay the November 2026 DLL's actual synthetic captures without Wine."""

import json
from hashlib import sha256
from zipfile import ZipFile

import pytest

from spec.tests.conftest import REFERENCE_DLL_DIR
from spec.tests.synthetic_cases import control_xrk
from tests.gps_synth import controls
from tests.reference_dll.audit_gps import audit


@pytest.mark.parametrize("name, data", controls().items())
def test_gps_controls(name, data, tmp_path):
    key = f"syn-{name}-xrk"
    source = tmp_path / f"{name}.xrk"
    source.write_bytes(control_xrk(data))
    with ZipFile(REFERENCE_DLL_DIR / "gps_controls.zip") as archive:
        for suffix in (".bin", ".json"):
            archive.extract(key + suffix, tmp_path / "dll")
    report = json.loads((tmp_path / "dll" / f"{key}.json").read_text())
    assert report["open_result"] > 0 and report["status"] == "ok"
    assert not report["errors"] and not report["null_fields"]
    assert report["groups"]["gps_derived"]["channels"] == 13
    entry = dict(id=key, path=source, sha256=sha256(source.read_bytes()).hexdigest())
    result = audit(entry, tmp_path)
    assert not result["unscored"] and "error" not in result
    raw = result["raw"]
    assert raw["extra_indices"] == {"duplicate": [2], "replay": [2], "reset": [2, 3]}.get(name, [1])
    assert raw["missing"] == raw["time_changes"] == sum(raw["changes"].values()) == 0
    assert result["supported"]["partial"] == (name == "mixed")
    assert result["supported"]["full"] == (name == "duplicate")
