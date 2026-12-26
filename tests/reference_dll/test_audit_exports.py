"""Optional integration checks against the real synthetic XDLL captures."""

from hashlib import sha256
import json
import os
from pathlib import Path

import numpy as np
import pytest

from tests.reference_dll.audit_pairs import DERIVED_SCALE
from tests.reference_dll.exhaustive_comparison import read_dll_binary


@pytest.fixture(scope="module")
def audit_root():
    location = os.environ.get("LIBXRK_AUDIT_DIR")
    if not location:
        pytest.skip("set LIBXRK_AUDIT_DIR to a completed audit directory")
    root = Path(location)

    return root


@pytest.fixture(scope="module")
def legacy_capture(audit_root):
    root = audit_root
    status = json.loads((root / "dll/syn-official-voltage-xrk.json").read_text())
    if DERIVED_SCALE[status["fingerprint"]["dll_sha256"]] == 1:
        pytest.skip("2018 controls require a DLL that accepts standalone synthetic inputs")

    def read(key):
        path = root / "dll" / (key + ".bin")
        status = json.loads(path.with_suffix(".json").read_text())
        assert status["mode"] == "native" and status["status"] in ("ok", "partial")
        assert all(
            e["api"] in {"get_GPS_channels_count", "get_GPS_raw_channels_count"}
            and e["result"] == -3
            for e in status["errors"]
        )
        assert path.stat().st_size == status["binary_bytes"]
        result = json.loads((root / "comparisons" / (key + ".json")).read_text())
        assert set(result) == {"cython", "rust", "construct"}
        return status, read_dll_binary(path), result

    return read


def test_every_synthetic_capture(audit_root, legacy_capture):
    root = audit_root
    rows = [json.loads(line) for line in (root / "synthetic.jsonl").read_text().splitlines()]
    assert len({r["id"] for r in rows}) == len(rows) >= 28
    for entry in rows:
        key = entry["id"]
        status, dll, results = legacy_capture(key)
        assert (
            sha256(Path(entry["path"]).read_bytes()).hexdigest()
            == entry["sha256"]
            == status["fingerprint"]["sha256"]
        )
        expected = (
            {"cython", "rust", "construct"}
            if key == "syn-lap-gap-xrk"
            else {"rust"} if key == "syn-mixed-conflict-xrk" else set()
        )
        assert {name for name, result in results.items() if "error" in result} == expected
        for name, result in results.items():
            if name in expected:
                continue
            assert len(result["channels"]) == sum(
                len(x)
                for x in [dll.regular_channels, dll.gps_derived_channels, dll.gps_raw_channels]
            )


def test_padded_slots(legacy_capture):
    _, dll, pairs = legacy_capture("syn-padded-burst-xrk")
    np.testing.assert_array_equal(dll.regular_channels[0].values, [1, 2, 3])
    for impl, mismatches in [("construct", 0), ("cython", 2), ("rust", 2)]:
        row = pairs[impl]["channels"][0]
        assert row["aligned"] == 3
        assert row["aligned_value"]["unequal"] == mismatches


def test_infinity_and_nan_policy(legacy_capture):
    _, dll, pairs = legacy_capture("syn-fp16-all-bits-xrk")
    values = dll.regular_channels[0].values
    assert np.isnan(values).sum() == 2046
    assert (values[[0x7C00, 0xFC00, 0x8000]].view("u8") == 0).all()
    for result in pairs.values():
        row = result["channels"][0]
        assert row["dll"] == row["lib"] == row["aligned"] == 65536
        assert row["aligned_value"]["unequal"] == 2


def test_real_dll_keeps_fractional_period(legacy_capture):
    _, dll, pairs = legacy_capture("syn-separate-streams-xrk")
    multi = next(ch for ch in dll.regular_channels if ch.name == "Multi")
    np.testing.assert_allclose(multi.times * 1000, [10, 20.5, 31, 40.5, 51], atol=1e-9, rtol=0)
    for result in pairs.values():
        row = next(ch for ch in result["channels"] if ch["name"] == "Multi")
        assert row["off_grid"] == 2 and row["aligned"] == 1


def test_2026_standalone_controls(audit_root):
    root = audit_root
    rows = [json.loads(line) for line in (root / "synthetic.jsonl").read_text().splitlines()]
    assert len({r["id"] for r in rows}) == len(rows) >= 28
    for entry in rows:
        key = entry["id"]
        path = root / "dll" / (key + ".bin")
        status = json.loads(path.with_suffix(".json").read_text())
        fingerprint = status["fingerprint"]
        if DERIVED_SCALE[fingerprint["dll_sha256"]] == 1000:
            pytest.skip("2026 standalone controls")
        assert status["mode"] == "native"
        assert (
            sha256(Path(entry["path"]).read_bytes()).hexdigest()
            == entry["sha256"]
            == fingerprint["sha256"]
        )
        if key == "syn-official-voltage-xrk":
            assert status["status"] == "ok"
            assert path.stat().st_size == status["binary_bytes"]
            dll = read_dll_binary(path)
            pairs = json.loads((root / "comparisons" / (key + ".json")).read_text())
            assert set(pairs) == {"cython", "rust", "construct"}
            for result in pairs.values():
                assert len(result["channels"]) == len(dll.regular_channels) + len(
                    dll.gps_derived_channels
                ) + len(dll.gps_raw_channels)
        else:
            assert status["status"] == "rejected"
            assert status["open_result"] == (-2 if key == "syn-compressed-bad-adler-xrz" else 0)
            assert not path.exists()


def test_2026_src_controls(audit_root):
    manifest = audit_root / "controls.jsonl"
    if not manifest.exists():
        pytest.skip("generate and capture --src-controls for this check")
    rows = [json.loads(line) for line in manifest.read_text().splitlines()]
    assert len({row["id"] for row in rows}) == len(rows) == 37
    for entry in rows:
        key = entry["id"]
        status = json.loads((audit_root / "dll" / (key + ".json")).read_text())
        if DERIVED_SCALE[status["fingerprint"]["dll_sha256"]] == 1000:
            pytest.skip("2026 controls")
        assert status["mode"] == "native"
        assert (
            sha256(Path(entry["path"]).read_bytes()).hexdigest()
            == entry["sha256"]
            == status["fingerprint"]["sha256"]
        )
        if key == "src-syn-compressed-bad-adler-xrz":
            assert status["status"] == "rejected" and status["open_result"] == -2
            continue
        assert status["status"] in ("ok", "partial")
        assert all("GPS_raw" in error["api"] for error in status["errors"])
        result = json.loads((audit_root / "comparisons" / (key + ".json")).read_text())
        assert set(result) == {"cython", "rust", "construct"}
        if key == "src-syn-padded-burst-xrk":
            for reader, errors in [("cython", 2), ("rust", 2), ("construct", 0)]:
                row = result[reader]["channels"][0]
                assert row["aligned"] == 3
                assert row["aligned_value"]["unequal"] == errors
        if key == "src-syn-fp16-all-bits-xrk":
            for comparison in result.values():
                plain, scaled = comparison["channels"][:2]
                assert plain["aligned"] == scaled["aligned"] == 65536
                assert plain["aligned_value"]["bits"] == 2048
                assert plain["aligned_value"]["unequal"] == 2
                assert scaled["aligned_value"]["unequal"] == 63488
