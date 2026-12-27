#!/usr/bin/env python
"""Extract an AIM session using 64-bit Windows Python under Wine.

The primary file is XDLL v1. All numbers are little endian.
* Magic b"XDLL" and uint32 version 1.
* Regular, derived GPS and raw GPS sections in that order. Each starts with
  a uint32 channel count. Each channel has its name and units as
  uint32-length-prefixed UTF-8, a uint32 sample count, that many float64
  times, and that many float64 values. The 2018 DLL reports whole-session
  derived GPS times in milliseconds and the other two groups in seconds.
  The 2026 DLL reports all three in seconds.
* A uint32 lap count followed by pairs of float64 start and duration in seconds.
* A uint32 metadata field count followed by length-prefixed UTF-8 key and value
  pairs.

The JSON report on stderr records DLL errors separately from the binary.
A failed sample query writes an empty channel, and a failed lap info query
writes NaNs at the affected lap index. Each has an error entry in the report.
When requested, the per-lap file contains contiguous float64 time (seconds) and value
arrays with byte offsets, lengths and channel/lap indexes in the report.

Usage:
    wine64 python.exe wine_exhaustive_extract.py INPUT XDLL [DLL] [LAP_DATA]

Use an ASCII-named scratch copy of INPUT. The DLL writes beside its input.
"""

import ctypes
from ctypes import POINTER, Structure, byref, c_char_p, c_double, c_int
import json
import os
import struct
import sys


METADATA_FIELDS = ("vehicle", "track", "racer", "championship", "venue_type")
CHANNEL_GROUPS = (
    ("regular", ""),
    ("gps_derived", "GPS_"),
    ("gps_raw", "GPS_raw_"),
)
DOUBLE_POINTER = POINTER(c_double)


class SessionTime(Structure):
    """The Windows CRT's struct tm."""

    _fields_ = [
        (f"tm_{name}", c_int)
        for name in ("sec", "min", "hour", "mday", "mon", "year", "wday", "yday", "isdst")
    ]


def bind(dll, name, result_type, *arg_types):
    function = getattr(dll, name)
    function.restype = result_type
    function.argtypes = arg_types
    return function


def decode(raw):
    # Preserve the DLL's original byte values (AIM text is not always UTF-8).
    return raw.decode("latin-1") if raw is not None else None


def write_count(output, n):
    output.write(struct.pack("<I", n))


def write_str(output, value):
    raw = value.encode("utf-8")
    write_count(output, len(raw))
    output.write(raw)


def count_or_error(result, report, api, **indexes):
    if result < 0:
        report["errors"].append(dict(api=api, result=result, **indexes))
        return 0
    return result


def get_samples(getter, args, count, report, api, **indexes):
    if not count:
        return 0, None, None
    times = (c_double * count)()
    values = (c_double * count)()
    result = getter(*args, times, values, count)
    if result != count:
        report["errors"].append(dict(api=api, result=result, expected=count, **indexes))
        return 0, None, None
    return count, times, values


def write_channel_section(output, lap_output, dll, handle, group, prefix, report):
    base = f"get_{prefix}channel"
    count_name = f"{base}s_count"
    channel_count = count_or_error(bind(dll, count_name, c_int, c_int)(handle), report, count_name)
    get_name = bind(dll, f"{base}_name", c_char_p, c_int, c_int)
    get_units = bind(dll, f"{base}_units", c_char_p, c_int, c_int)
    get_count = bind(dll, f"{base}_samples_count", c_int, c_int, c_int)
    get_data = bind(
        dll, f"{base}_samples", c_int, c_int, c_int, DOUBLE_POINTER, DOUBLE_POINTER, c_int
    )
    group_report = {"channels": channel_count, "samples": 0}
    report["groups"][group] = group_report

    lap_base = f"get_lap_{prefix}channel"
    if lap_output is not None:
        get_lap_count = bind(dll, f"{lap_base}_samples_count", c_int, c_int, c_int, c_int)
        get_lap_data = bind(
            dll,
            f"{lap_base}_samples",
            c_int,
            c_int,
            c_int,
            c_int,
            DOUBLE_POINTER,
            DOUBLE_POINTER,
            c_int,
        )
        group_report["lap_channels"] = []

    write_count(output, channel_count)
    for channel in range(channel_count):
        for getter, suffix in ((get_name, "name"), (get_units, "units")):
            value = decode(getter(handle, channel))
            if value is None:
                report["null_fields"].append({"api": f"{base}_{suffix}", "channel": channel})
            write_str(output, value or "")

        count = count_or_error(
            get_count(handle, channel), report, f"{base}_samples_count", channel=channel
        )
        n, times, values = get_samples(
            get_data, (handle, channel), count, report, f"{base}_samples", channel=channel
        )
        group_report["samples"] += n
        write_count(output, n)
        if n:
            output.write(times)
            output.write(values)
        del times, values

        if lap_output is not None:
            lap_entries = []
            group_report["lap_channels"].append(lap_entries)
            for lap in range(report["laps"]):
                count = count_or_error(
                    get_lap_count(handle, lap, channel),
                    report,
                    f"{lap_base}_samples_count",
                    channel=channel,
                    lap=lap,
                )
                n, times, values = get_samples(
                    get_lap_data,
                    (handle, lap, channel),
                    count,
                    report,
                    f"{lap_base}_samples",
                    channel=channel,
                    lap=lap,
                )
                lap_entries.append([n, lap_output.tell()])
                if n:
                    lap_output.write(times)
                    lap_output.write(values)


def extract(dll, input_path, output_path, lap_path, gps_only=False):
    report = {
        "status": "ok",
        "groups": {},
        "errors": [],
        "null_fields": [],
    }
    for field in ("date", "time"):
        getter = bind(dll, f"get_library_{field}", c_char_p)
        report[f"library_{field}"] = decode(getter())

    open_file = bind(dll, "open_file", c_int, c_char_p)
    handle = open_file(os.path.abspath(input_path).encode("ascii"))
    report["open_result"] = handle
    if handle <= 0 and hasattr(dll, "get_last_open_error"):
        report["open_error"] = decode(bind(dll, "get_last_open_error", c_char_p)())
    if handle <= 0:
        report["status"] = "rejected"
        return report

    close_file = bind(dll, "close_file_i", c_int, c_int)
    try:
        get_date = bind(dll, "get_date_and_time", POINTER(SessionTime), c_int)
        date = get_date(handle)
        report["session_time"] = (
            {name: getattr(date.contents, name) for name, _ in SessionTime._fields_}
            if date
            else None
        )
        if hasattr(dll, "get_session_duration"):
            duration = c_double()
            get_duration = bind(dll, "get_session_duration", c_int, c_int, DOUBLE_POINTER)
            result = get_duration(handle, byref(duration))
            report["duration_result"] = result
            report["session_duration"] = duration.value
        lap_count = bind(dll, "get_laps_count", c_int, c_int)
        report["laps"] = count_or_error(lap_count(handle), report, "get_laps_count")
        lap_info = bind(dll, "get_lap_info", c_int, c_int, c_int, DOUBLE_POINTER, DOUBLE_POINTER)
        lap_output = open(lap_path, "wb") if lap_path is not None else None
        try:
            with open(output_path, "wb") as output:
                output.write(b"XDLL")
                write_count(output, 1)
                for group, prefix in CHANNEL_GROUPS:
                    if gps_only and group == "regular":
                        write_count(output, 0)
                        continue
                    write_channel_section(output, lap_output, dll, handle, group, prefix, report)

                write_count(output, report["laps"])
                for lap in range(report["laps"]):
                    start = c_double()
                    duration = c_double()
                    result = lap_info(handle, lap, byref(start), byref(duration))
                    if result != 1:
                        report["errors"].append(
                            {"api": "get_lap_info", "lap": lap, "result": result}
                        )
                        start.value = duration.value = float("nan")
                    output.write(struct.pack("<dd", start.value, duration.value))

                write_count(output, len(METADATA_FIELDS))
                for key in METADATA_FIELDS:
                    api = f"get_{key}_name"
                    if key == "venue_type" and not hasattr(dll, api):
                        api = "get_session_type_name"
                    value = decode(bind(dll, api, c_char_p, c_int)(handle))
                    if value is None:
                        report["null_fields"].append({"api": api})
                    write_str(output, key)
                    write_str(output, value or "")
        finally:
            if lap_output is not None:
                lap_output.close()
    finally:
        report["close_result"] = close_file(handle)
        if report["close_result"] <= 0:
            report["errors"].append({"api": "close_file_i", "result": report["close_result"]})

    if report["errors"]:
        report["status"] = "partial"
    return report


def main():
    gps_only = "--gps-only" in sys.argv
    if gps_only:
        sys.argv.remove("--gps-only")
    if not 3 <= len(sys.argv) <= 5:
        raise SystemExit("Usage: wine_exhaustive_extract.py INPUT XDLL [DLL] [LAP_DATA]")
    default_dll = os.path.join(os.path.dirname(__file__), "MatLabXRK-2017-64-ReleaseU.dll")
    dll_path = sys.argv[3] if len(sys.argv) >= 4 else default_dll
    lap_path = sys.argv[4] if len(sys.argv) >= 5 else None
    ctypes.windll.kernel32.SetErrorMode(0x0001 | 0x0002 | 0x8000)
    report = extract(ctypes.CDLL(dll_path), sys.argv[1], sys.argv[2], lap_path, gps_only)
    if report["status"] == "rejected":
        raise SystemExit(json.dumps(report))
    # Keep legacy caller's stdout completion marker and send diagnostics to stderr.
    print(json.dumps(report), file=sys.stderr)
    print("OK")


if __name__ == "__main__":
    main()
