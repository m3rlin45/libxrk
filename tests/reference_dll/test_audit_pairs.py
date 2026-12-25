"""No Wine dependency. Exercise the comparator against adversarial inputs."""

import pytest
import numpy as np
import pyarrow as pa
from tests.reference_dll.audit_pairs import (
    align,
    compare,
    compare_channel,
    numeric,
    failed_raw_slots,
)
from tests.reference_dll.exhaustive_comparison import DllChannel, DllData
from libxrk import LogFile


def test_join_stable_after_clock_reset():
    a = np.array([2, 1, 1, 1, 4])
    b = np.array([1, 1, 2, 3, 3])
    i, j = align(a, b)
    assert list(zip(i, j)) == [(1, 0), (2, 1), (0, 2)]


def test_empty_intersection_is_not_equality():
    ch = DllChannel("A", "", 2, np.array([0.01, 0.02]), np.array([1.0, 2.0]))
    table = pa.table({"timecodes": [30, 40], "A": [1, 2]})
    result = compare_channel(ch, table, "A", 1)
    assert result["aligned"] == 0 and result["time_ms"] == 2
    assert result["position_value"]["bits"] == 0


def test_distinguish_payload_sign_sentinel_and_tolerance():
    a = np.array([-0.0, np.nan, np.inf, 1.0, 1.0])
    b = np.array([0.0, np.nan, -np.inf, 1.0 + 1e-9, 2.0])
    b.view("u8")[1] += 1
    r = numeric(a, b)
    assert [r[k] for k in ("bits", "unequal", "nonfinite", "beyond")] == [5, 3, 1, 2]


def test_grid_count_drift_and_unmatched():
    ch = DllChannel("A", "m", 3, np.array([0.0011, 0.002, 0.003]), np.array([1.0, 2.0, 3.0]))
    table = pa.table({"timecodes": [1, 3], "A": [1, 3]})
    r = compare_channel(ch, table, "A", 1)
    assert ch.sample_count > r["lib"]
    assert r["aligned"] == 1 and r["off_grid"] == 1
    assert r["aligned_value"]["bits"] == 0
    assert r["position_value"]["bits"] == 1


def test_duplicate_names_never_reuse_a_channel():
    ch = DllChannel("A", "m", 1, np.array([0.001]), np.array([1.0]))
    table = pa.table({"timecodes": [1], "A": [1]})
    log = LogFile({"A": table}, None, {}, "input")
    data = DllData([ch, ch], [], [], [], {})
    r = compare(log, data)
    assert all(c["ambiguous"] and "aligned" not in c for c in r["channels"])
    assert r["only_lib"] == {"A": 1}


def test_gps_channel_collision_and_distinct_time_units():
    def table(name, value):
        return pa.table({"timecodes": [500], name: [value]})

    def ch(name, time, value):
        return DllChannel(name, "", 1, np.array([time]), np.array([value]))

    names = ["GPS_InlineAcc", "GPS_InlineAcc dup 2", "GPS_ITOW", "GPS_Satellites"]
    log = LogFile({name: table(name, i) for i, name in enumerate(names)}, None, {}, "input")
    data = DllData(
        [ch(names[0], 0.5, 1)], [ch("GPS LonAcc", 500.0, 0)], [ch("N Satellites", 0.5, 3)], [], {}
    )
    rows = compare(log, data)["channels"]
    assert [r["target"] for r in rows] == [names[1], names[0], names[3]]
    assert all(r["aligned"] == 1 and not r["aligned_value"]["bits"] for r in rows)


def test_inventory_distinguishes_compression_damage_and_copies(tmp_path):
    import zlib
    from spec.audit_inventory import inventory

    raw = b"sample" * 250
    compressed = zlib.compress(raw, 2)
    assert compressed[:2] == b"x\x5e"
    (tmp_path / "a.xrk").write_bytes(raw)
    (tmp_path / "b.XRK").write_bytes(raw)
    (tmp_path / "c.xrz").write_bytes(compressed)
    (tmp_path / "d.xrz").write_bytes(compressed[:-1])
    (tmp_path / "e.xrz").write_bytes(compressed[:-1] + bytes([compressed[-1] ^ 1]))
    a, c, d, e = inventory([tmp_path])
    assert len(a["aliases"]) == 1
    assert a["payload"] == c["payload"] == d["payload"]
    assert c["zlib_eof"] and not d["zlib_eof"]
    assert e["zlib_error"] and e["payload"] is None


def test_seconds_and_display_aliases_with_gps():
    def channel(name):
        return DllChannel(name, "", 2, np.array([0.5, 0.6]), np.array([1.0, 2.0]))

    names = [
        "GPS_InlineAcc dup 2",
        "GPS_Speed",
        "GPS Speed",
        "GPS_ITOW",
        "GPS_Week",
        "LR_Shock_Pot",
    ]
    tables = {n: pa.table({"timecodes": [500, 600], n: [1, 2]}) for n in names}
    log = LogFile(tables, None, {}, "input")
    data = DllData(
        [
            channel("GPS InlineAcc (not logged)"),
            channel("GPS Speed (not logged)"),
            channel("LR Shock Pot"),
        ],
        [channel("GPS Speed")],
        [channel("ITOW"), channel("Week N"), channel("")],
        [],
        {},
    )
    rows = compare(log, data, derived_scale=1)["channels"]
    assert [row["target"] for row in rows] == [
        names[0],
        names[1],
        names[5],
        names[2],
        names[3],
        names[4],
        None,
    ]
    assert all(row["aligned"] == 2 for row in rows[:-1])
    assert "interpolation" in rows[3]
    assert "aligned" not in rows[-1]


def test_ambiguous_alias_is_unmatched():
    log = LogFile(
        {name: pa.table({"timecodes": [1], name: [2]}) for name in ["A B", "A_B"]},
        None,
        {},
        "input",
    )
    ch = DllChannel("A B (not logged)", "", 1, np.array([0.001]), np.array([2.0]))
    result = compare(log, DllData([ch], [], [], [], {}))
    assert "aligned" not in result["channels"][0]
    assert len(result["only_lib"]) == 2


def test_partial_capture_only_compares_usable_channels():
    errors = [
        {"api": "get_GPS_channels_count", "result": -3},
        {"api": "get_GPS_raw_channel_samples_count", "result": -2, "channel": 0},
        {"api": "get_lap_GPS_raw_channel_samples_count", "result": -3, "channel": 0, "lap": 0},
    ]
    failures = failed_raw_slots({"status": "partial", "errors": errors})
    assert failures == {0: [errors[1]]}
    ch = DllChannel("ITOW", "", 0, np.array([]), np.array([]))
    log = LogFile({"GPS_ITOW": pa.table({"timecodes": [1], "GPS_ITOW": [1]})}, None, {}, "input")
    row = compare(log, DllData([], [], [ch], [], {}), failed_raw=failures)["channels"][0]
    assert row["errors"] == [errors[1]]
    assert "aligned" not in row


@pytest.mark.parametrize("status", ["rejected", "error", "partial", "timeout"])
def test_incomplete_captures_are_not_scored(status):
    with pytest.raises(ValueError, match="Incomplete DLL capture"):
        failed_raw_slots({"status": status, "errors": [{"api": "get_channel_samples"}]})
