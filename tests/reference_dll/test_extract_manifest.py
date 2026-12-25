"""Regression checks for preserving the distinction between missing data and zeros."""

from argparse import Namespace
from ctypes import c_double
from hashlib import sha256
import json
import zlib

import pytest

from . import extract_manifest
from .wine_exhaustive_extract import get_samples


@pytest.mark.parametrize("returned", [-1, 0, 1])
def test_failed_dll_sample_query_keeps_no_buffer(returned):
    report = {"errors": []}

    def get_data(_file, _channel, times, values, _count):
        times[0] = 1.5
        values[0] = 12.0
        return returned

    assert get_samples(get_data, (1, 0), 2, report, "get_channel_samples", channel=0) == (
        0,
        None,
        None,
    )
    assert report["errors"] == [
        {"api": "get_channel_samples", "result": returned, "expected": 2, "channel": 0}
    ]


def test_successful_dll_sample_query_preserves_values():
    def get_data(_file, _channel, times, values, count):
        times[0] = 1.5
        values[0] = -0.0
        return count

    report = {"errors": []}
    n, times, values = get_samples(get_data, (1, 0), 1, report, "get_channel_samples")
    assert n == 1
    assert bytes(times) == bytes(c_double(1.5))
    assert bytes(values) == bytes(c_double(-0.0))
    assert not report["errors"]


def test_xrz_fallback_keeps_native_failure_and_verifies_input(tmp_path, monkeypatch):
    payload = b"telemetry"
    compressed = zlib.compress(payload)
    source = tmp_path / "original.xrz"
    source.write_bytes(compressed)
    output = tmp_path / "out"
    output.mkdir()
    args = Namespace(output=output, resume=False, per_lap=True, xrz_fallback=True)
    inputs = []

    def run_wine(_args, _env, scratch, binary, laps):
        inputs.append(scratch)
        assert scratch.parent != source.parent
        if scratch.suffix == ".xrz":
            assert scratch.read_bytes() == compressed
            scratch.write_bytes(b"mock DLL modified this copy")
            return {"status": "rejected", "open_result": 0}
        assert scratch.read_bytes() == payload
        binary.write_bytes(b"mock XDLL")
        laps.write_bytes(b"mock laps")
        return {"status": "ok"}

    monkeypatch.setattr(extract_manifest, "run_wine", run_wine)
    record = {
        "id": "case",
        "path": str(source),
        "sha256": sha256(compressed).hexdigest(),
        "payload": sha256(payload).hexdigest(),
    }

    assert extract_manifest.extract_record(args, {}, {}, record) == ("case", "ok")
    report = json.loads((output / "case.json").read_text())
    assert report["native_attempt"]["status"] == "rejected"
    assert report["mode"] == "decompressed_xrz"
    assert report["payload_sha256"] == record["payload"]
    assert (output / "case.bin").read_bytes() == b"mock XDLL"
    assert (output / "case.laps.bin").read_bytes() == b"mock laps"
    assert source.read_bytes() == compressed
    assert [p.suffix for p in inputs] == [".xrz", ".xrk"]
    assert not any(p.exists() for p in inputs)

    source.write_bytes(b"changed source")
    assert extract_manifest.extract_record(args, {}, {}, record) == ("case", "error")
    assert not (output / "case.bin").exists()
    assert not (output / "case.laps.bin").exists()
