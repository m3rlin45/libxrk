"""Checks for the comparison machinery used by the corpus audit."""

import numpy as np
import pyarrow as pa

from libxrk import LogFile
from spec.audit_parsers import compare_arrays, compare_logs


def test_numeric_and_bit_mismatches_are_distinct():
    left = np.array([0x0000, 0x7E00, 0x3C00], dtype=np.uint16).view(np.float16)
    right = np.array([0x8000, 0x7E01, 0x4000], dtype=np.uint16).view(np.float16)
    report = compare_arrays(left, right)
    assert report["compared"] == 3
    assert report["bit_mismatches"] == 3
    assert report["numeric_mismatches"] == 1
    assert report["first_bits"] == {"index": 0, "left": 0, "right": 0x8000}


def test_mixed_numeric_types_keep_large_integer_differences():
    left = np.array([2**53 + 1], dtype=np.int64)
    right = np.array([2**53], dtype=np.float64)
    report = compare_arrays(left, right)
    assert report["numeric_mismatches"] == 1
    assert "bit_mismatches" not in report


def test_log_comparison_reports_nullable_fields_and_timestamp_membership():
    time = pa.field("timecodes", pa.int64(), nullable=False)
    value = pa.field("sample", pa.int64(), nullable=False)
    left = pa.table([[0, 1, 2], [10, 20, 30]], schema=pa.schema([time, value]))
    right = pa.table({"timecodes": [0, 2, 3], "sample": [10, 30, 40]})
    left_log = LogFile({"sample": left}, pa.table({}), {"metadata": {"key": -0.0}}, "")
    right_log = LogFile({"sample": right}, pa.table({}), {"metadata": {"key": 0.0}}, "")
    report = compare_logs(left_log, right_log)
    channel = report["channels"]["sample"]
    assert channel["schemas"][0][0][2] is False
    assert channel["schemas"][1][0][2] is True
    assert channel["columns"]["timecodes"]["numeric_mismatches"] == 2
    assert channel["common_timestamps"] == {
        "left_only": 1,
        "right_only": 1,
        "values": {
            "length": [2, 2],
            "compared": 2,
            "numeric_mismatches": 0,
            "null_mismatches": 0,
            "bit_mismatches": 0,
        },
    }
    assert report["metadata"][0]["path"] == ("metadata", "key")
    assert "bits" in report["metadata"][0]
