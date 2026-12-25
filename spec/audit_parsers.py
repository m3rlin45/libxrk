"""Compare Cython, Rust, and Construct on a JSONL manifest of XRK/XRZ inputs.

Run from the repository root using `uv run python -m spec.audit_parsers`.
Each manifest line needs an id and path. If present, sha256 validates the input
before parsing. Results are written atomically to one JSON document per input.

Channel comparisons include the shared positional prefix and account for
unmatched rows through the original lengths. When timestamps differ and are
strictly increasing, the report also compares values at common timestamps.
The Construct projection uses the shared GPS pipeline and records any
expansion streams supplied beyond the stock sample accessors.
"""

import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
from io import StringIO
from itertools import combinations, repeat
import json
from pathlib import Path
import pickle
import struct
import time
import traceback
from typing import Any
import warnings

import numpy as np

from libxrk._aim_xrk_cy import aim_xrk as cython_parse
from libxrk._aim_xrk_rs import aim_xrk as rust_parse
from spec.audit_spec import normalize_spec
from spec.xrk_format import parse_xrk_file


_DATA_MESSAGE_OVERHEAD = {"S": 9, "G": 9, "M": 11, "V1": 12, "V2": 12, "V3": 8}


def _display(value):
    if isinstance(value, np.generic):
        value = value.item()
    if isinstance(value, float) and not np.isfinite(value):
        return repr(value)
    if isinstance(value, bytes):
        return {"hex": value.hex()}
    if isinstance(value, dict):
        return {str(k): _display(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_display(v) for v in value]
    return value


def _metadata_differences(left, right, path=()):
    if type(left) is not type(right):
        return [{"path": path, "left": _display(left), "right": _display(right), "type": True}]
    if isinstance(left, dict):
        differences = []
        if set(left) == set(right) and list(left) != list(right):
            differences.append({"path": path, "key_order": [list(left), list(right)]})
        for key in left:
            if key in right:
                differences.extend(_metadata_differences(left[key], right[key], (*path, key)))
            else:
                differences.append({"path": (*path, key), "only_left": _display(left[key])})
        for key in right:
            if key not in left:
                differences.append({"path": (*path, key), "only_right": _display(right[key])})
        return differences
    if isinstance(left, (tuple, list)):
        differences = []
        if len(left) != len(right):
            differences.append({"path": path, "length": [len(left), len(right)]})
        for i, (a, b) in enumerate(zip(left, right)):
            differences.extend(_metadata_differences(a, b, (*path, i)))
        return differences
    if isinstance(left, float):
        left_bits, right_bits = struct.pack("<d", left), struct.pack("<d", right)
        if left_bits == right_bits:
            return []
        return [
            {
                "path": path,
                "left": _display(left),
                "right": _display(right),
                "bits": [left_bits.hex(), right_bits.hex()],
            }
        ]
    if left != right:
        return [{"path": path, "left": _display(left), "right": _display(right)}]
    return []


def _example(mask, left, right):
    i = int(np.argmax(mask))
    return {"index": i, "left": _display(left[i]), "right": _display(right[i])}


def compare_arrays(left, right, left_null=None, right_null=None):
    """Compare each positional value and, for matching numeric dtypes, each bit."""
    size = min(len(left), len(right))
    a, b = left[:size], right[:size]
    if left_null is None and right_null is None and a.dtype == b.dtype:
        if a.dtype.kind in "bifu":
            unsigned = np.dtype(f"u{a.dtype.itemsize}")
            if np.array_equal(a.view(unsigned), b.view(unsigned)):
                return {
                    "length": [len(left), len(right)],
                    "compared": size,
                    "null_mismatches": 0,
                    "numeric_mismatches": 0,
                    "bit_mismatches": 0,
                }
        elif np.array_equal(a, b):
            return {
                "length": [len(left), len(right)],
                "compared": size,
                "null_mismatches": 0,
                "numeric_mismatches": 0,
            }
    left_null = left_null[:size] if left_null is not None else np.zeros(size, dtype=bool)
    right_null = right_null[:size] if right_null is not None else np.zeros(size, dtype=bool)
    null_mismatch = left_null ^ right_null
    valid = ~(left_null | right_null)
    both_numeric = a.dtype.kind in "bifu" and b.dtype.kind in "bifu"
    if both_numeric and a.dtype.kind != b.dtype.kind:
        # NumPy promotes int64/uint64 mixed with float to float64 and
        # can mask loss of large integers. Python scalar comparison is exact.
        numeric_mismatch = np.not_equal(a.astype(object), b.astype(object)) & valid
    else:
        numeric_mismatch = np.not_equal(a, b) & valid
    if a.dtype.kind == b.dtype.kind == "f":
        numeric_mismatch &= ~(np.isnan(a) & np.isnan(b))
    result: dict[str, Any] = {
        "length": [len(left), len(right)],
        "compared": size,
        "null_mismatches": int(np.count_nonzero(null_mismatch)),
        "numeric_mismatches": int(np.count_nonzero(numeric_mismatch)),
    }
    if result["numeric_mismatches"]:
        result["first_numeric"] = _example(numeric_mismatch, a, b)
    if result["null_mismatches"]:
        result["first_null"] = _example(null_mismatch, left_null, right_null)
    if a.dtype == b.dtype and a.dtype.kind in "bifu":
        unsigned = np.dtype(f"u{a.dtype.itemsize}")
        a_bits, b_bits = a.view(unsigned), b.view(unsigned)
        bit_mismatch = (a_bits != b_bits) & valid
        result["bit_mismatches"] = int(np.count_nonzero(bit_mismatch))
        if result["bit_mismatches"]:
            result["first_bits"] = _example(bit_mismatch, a_bits, b_bits)
    return result


def _numeric_column(column):
    if column.null_count:
        # Fill nulls before converting to NumPy to preserve the physical dtype.
        import pyarrow as pa

        if pa.types.is_integer(column.type) or pa.types.is_floating(column.type):
            return column.fill_null(0).to_numpy(zero_copy_only=False)
    return column.to_numpy(zero_copy_only=False)


def _column_differences(left, right):
    return compare_arrays(
        _numeric_column(left),
        _numeric_column(right),
        left.is_null().to_numpy(zero_copy_only=False) if left.null_count else None,
        right.is_null().to_numpy(zero_copy_only=False) if right.null_count else None,
    )


def _has_differences(result):
    return (
        result["length"][0] != result["length"][1]
        or result["numeric_mismatches"]
        or result["null_mismatches"]
        or result.get("bit_mismatches", 0)
    )


def _compare_common_timestamps(left, right, name):
    a = left.column("timecodes").to_numpy()
    b = right.column("timecodes").to_numpy()
    if np.any(a[1:] <= a[:-1]) or np.any(b[1:] <= b[:-1]):
        return {"skipped": "timestamps are not strictly increasing"}
    _, left_indices, right_indices = np.intersect1d(a, b, assume_unique=True, return_indices=True)
    return {
        "left_only": len(a) - len(left_indices),
        "right_only": len(b) - len(right_indices),
        "values": _column_differences(
            left.column(name).take(left_indices), right.column(name).take(right_indices)
        ),
    }


def _table_differences(left, right):
    result: dict[str, Any] = {"compared": 0, "columns": {}}
    if not left.schema.equals(right.schema, check_metadata=True):
        result["schemas"] = [
            [
                (field.name, str(field.type), field.nullable, _display(field.metadata or {}))
                for field in table.schema
            ]
            for table in (left, right)
        ]
        result["schema_metadata"] = [
            _display(table.schema.metadata or {}) for table in (left, right)
        ]
    for name in left.column_names:
        if name not in right.column_names:
            continue
        a, b = left.column(name), right.column(name)
        values = _column_differences(a, b)
        result["compared"] += values["compared"]
        if _has_differences(values):
            result["columns"][name] = values
    return result


def compare_logs(left, right):
    """Return machine-readable results including every differing table/key."""
    a, b = left.channels, right.channels
    result: dict[str, Any] = {
        "only_left": sorted(a.keys() - b.keys()),
        "only_right": sorted(b.keys() - a.keys()),
        "shared": len(a.keys() & b.keys()),
        "channel_order_equal": list(a) == list(b),
        "sample_rows_compared": 0,
        "channels": {},
        "metadata": _metadata_differences(left.metadata, right.metadata),
    }
    for name in sorted(a.keys() & b.keys()):
        table = _table_differences(a[name], b[name])
        result["sample_rows_compared"] += min(a[name].num_rows, b[name].num_rows)
        if "timecodes" in table["columns"]:
            table["common_timestamps"] = _compare_common_timestamps(a[name], b[name], name)
        if table["columns"] or "schemas" in table:
            result["channels"][name] = table
    if left.laps is not None and right.laps is not None:
        result["laps"] = _table_differences(left.laps, right.laps)
    else:
        result["laps"] = {"has_laps_table": [left.laps is not None, right.laps is not None]}
    return result


def _spec_parse(path, details, raw_output, raw_size):
    parsed = parse_xrk_file(path)
    recognized_bytes = 0
    families = Counter()
    for message in parsed.messages:
        kind = message.msg_type
        if kind == "header":
            families[kind] += 1
            recognized_bytes += 20 + len(message.raw_payload)
        else:
            data = message.parsed
            if kind == "c":
                kind = data["variant"]
            families[kind] += 1
            recognized_bytes += _DATA_MESSAGE_OVERHEAD[kind] + len(data["data"])
    details.update(
        leftover_bytes=parsed.leftover_bytes,
        header_messages=families["header"],
        data_messages=len(parsed.messages) - families["header"],
        recognized_frames=dict(families),
        recognized_frame_bytes=recognized_bytes,
        gps_records=len(parsed.gps_payloads),
        gnfi_records=len(parsed.gnfi_payloads),
        lap_records=len(parsed.get_laps()),
        channel_definitions=len(parsed.channels),
        channel_streams=len(parsed.streams),
    )
    if raw_size is not None:
        details["bytes_outside_recognized_frames"] = raw_size - recognized_bytes
    gps_input = parsed.gps_input()
    if raw_output is not None:
        _write_pickle(raw_output, {"gps_input": gps_input, "lap_records": parsed.get_laps()})
    details["expansion_projection"] = {}
    return normalize_spec(parsed, path, details["expansion_projection"], gps_input)


def _write_pickle(path, value):
    temporary = path.with_suffix(".tmp")
    with temporary.open("wb") as stream:
        pickle.dump(value, stream, protocol=pickle.HIGHEST_PROTOCOL)
    temporary.replace(path)


def _write_result(path, result):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(result, ensure_ascii=True, allow_nan=False) + "\n")
    temporary.replace(path)


def audit_entry(entry, output, spec_output):
    path = Path(entry["path"])
    result = {"input": entry, "parsers": {}, "pairs": {}}
    report = output / f'{entry["id"]}.json'
    try:
        if expected := entry.get("sha256"):
            with path.open("rb") as stream:
                hasher = sha256()
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    hasher.update(block)
                digest = hasher.hexdigest()
            if digest != expected:
                raise ValueError(f"Manifest SHA-256 {expected} differs from input {digest}")
    except Exception as error:
        result["input_error"] = str(error)
        _write_result(report, result)
        return result

    logs = {}
    for name, parse in (("cython", cython_parse), ("rust", rust_parse), ("construct", _spec_parse)):
        started = time.perf_counter()
        stdout, stderr = StringIO(), StringIO()
        details: dict[str, Any] = {}
        try:
            with (
                redirect_stdout(stdout),
                redirect_stderr(stderr),
                warnings.catch_warnings(record=True) as issued,
            ):
                warnings.simplefilter("always")
                if name == "construct":
                    raw_output = (
                        spec_output / f'{entry["id"]}.gps-input.pkl' if spec_output else None
                    )
                    log = parse(str(path), details, raw_output, entry.get("raw_size"))
                else:
                    log = parse(str(path))
                if name == "construct" and spec_output is not None:
                    _write_pickle(spec_output / f'{entry["id"]}.pkl', log)
                logs[name] = log
            details.update(
                status="ok",
                channels={channel: table.num_rows for channel, table in log.channels.items()},
                laps=log.laps.num_rows if log.laps is not None else None,
                metadata_keys=list(log.metadata),
            )
        except BaseException as error:
            # PyO3 exposes an unwinding Rust panic as a BaseException subclass.
            if not isinstance(error, Exception) and type(error).__name__ != "PanicException":
                raise
            details.update(
                status="error",
                error_type=type(error).__name__,
                error=str(error),
                traceback=traceback.format_exc()[-8000:],
            )
        details.update(
            elapsed_seconds=round(time.perf_counter() - started, 3),
            stdout=stdout.getvalue(),
            stderr=stderr.getvalue(),
            warnings=[
                {"category": warning.category.__name__, "message": str(warning.message)}
                for warning in issued
            ],
        )
        result["parsers"][name] = details

    for (left_name, left), (right_name, right) in combinations(logs.items(), 2):
        pair = f"{left_name}:{right_name}"
        try:
            result["pairs"][pair] = compare_logs(left, right)
        except Exception as error:
            result["pairs"][pair] = {
                "comparison_error": str(error),
                "traceback": traceback.format_exc()[-8000:],
            }
    _write_result(report, result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path, help="JSONL manifest with id, path, optional sha256")
    parser.add_argument("output", type=Path, help="directory for per-input JSON results")
    parser.add_argument(
        "--spec-output",
        type=Path,
        help="directory for optional Construct output and raw GPS input pickles",
    )
    parser.add_argument("--jobs", type=int, default=1)
    args = parser.parse_args()
    entries = [json.loads(line) for line in args.manifest.read_text().splitlines() if line]
    ids = [entry["id"] for entry in entries]
    if len(set(ids)) != len(ids) or any(not x or Path(x).name != x for x in ids):
        parser.error("each id must be a unique, non-empty path component")
    args.output.mkdir(parents=True, exist_ok=True)
    if args.spec_output is not None:
        args.spec_output.mkdir(parents=True, exist_ok=True)

    def report(results):
        for i, result in enumerate(results, 1):
            states = {name: entry["status"] for name, entry in result["parsers"].items()}
            print(f'{i}/{len(entries)} {result["input"]["id"]} {states}', flush=True)

    if args.jobs == 1:
        report(audit_entry(entry, args.output, args.spec_output) for entry in entries)
    else:
        with ProcessPoolExecutor(max_workers=args.jobs) as pool:
            report(pool.map(audit_entry, entries, repeat(args.output), repeat(args.spec_output)))


if __name__ == "__main__":
    main()
