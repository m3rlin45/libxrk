"""Offline controls with independent DLL observations."""

import numpy as np

from tests.gps_synth import gps_record
from .audit_gps import raw, totals
from .exhaustive_comparison import DllChannel


def compare(receiver, dll, times, positions):
    data = b"".join(
        gps_record(t, itow=i, ecef_cm=(i, 0, 0)) for t, i in zip(times, receiver, strict=True)
    )
    grid = np.array([1, 1.04, 1.08])
    channels = {
        "ITOW": DllChannel("ITOW", "ms", 3, grid, np.array(dll)),
        "ECEF position_X": DllChannel("ECEF position_X", "m", 3, grid, np.array(positions)),
    }
    return raw(data, channels, np.array(times))


def test_duplicate_logger_slot():
    row = compare([10, 20, 30, 40], [10, 20, 40], [1000, 1040, 1040, 1080], [0.1, 0.2, 0.4])
    assert row["extra_indices"] == [2]
    assert row["time_changes"] == row["changes"]["ECEF position_X"] == 0
    copies = [dict(rows=4, raw=row, stream="same")] * 2
    counts = totals(copies + [dict(rows=4, stream="other", error="rejected")])
    assert counts["files"]["extra"] == counts["streams"]["files"] == 2
    assert counts["streams"]["extra"] == counts["streams"]["scored"] == 1


def test_missing_and_changed_fields():
    row = compare([10, 30], [10, 20, 30], [1000, 1081], [0.1, 0.2, 0.31])
    assert row["missing_indices"] == [1]
    assert row["time_changes"] == row["changes"]["ECEF position_X"] == 1


def test_equal_length_preserves_source_order():
    row = compare([10, 30, 20], [10, 20, 30], [1000, 1080, 1040], [0.1, 0.2, 0.3])
    assert row["time_changes"] == row["changes"]["ITOW"] == 2


def test_adjacent_replay():
    row = compare([10, 20, 20, 40], [10, 20, 40], [1000, 1040, 1040, 1080], [0.1, 0.2, 0.4])
    assert row["extra_indices"] == row["replays"] == [2]
