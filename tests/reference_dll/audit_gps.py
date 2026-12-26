"""uv run python -m tests.reference_dll.audit_gps MANIFEST ROOT --jobs 2 > private.jsonl

Read extract_manifest captures in ROOT/dll. Raw ECEF uses cm and cm/s,
ITOW ms, Week N weeks. Derived series use exact-ms joins and, separately,
linear DLL interpolation within strictly increasing coverage (compare_channel).
"""

import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from difflib import SequenceMatcher
from hashlib import sha256
from itertools import repeat
import json
from pathlib import Path

import numpy as np

from libxrk._aim_xrk_cy import _decode_sequence, aim_xrk
from tests.xrk_patch import load_bytes
from .audit_pairs import (
    GPS_DERIVED_NAME_MAP,
    compare_channel,
    failed_raw_slots,
    read_dll_binary,
)
from .extract_manifest import read_manifest

NOVEMBER = "a137bd447889f99d90fc34b7fc515edae5c4d2f95024c77d1a0c228abe4c3da4"
FIELDS = {"ITOW": (4, "<u4"), "Week N": (12, "<u2"), "N Satellites": (51, "u1")}
for field, offset in [("position", 16), ("velocity", 32)]:
    for i, axis in enumerate("XYZ"):
        FIELDS[f"ECEF {field}_{axis}"] = (offset + 4 * i, "<i4")


def source_order(dll, lib):
    """Pair substitutions positionally. Anchor insertions on ordered receiver observations."""
    a, b = np.arange(len(dll)), np.arange(len(lib))
    if len(a) == len(b):
        return a, b
    pairs = []
    for _, i, j, k, l in SequenceMatcher(None, dll, lib, autojunk=False).get_opcodes():
        n = min(j - i, l - k)
        pairs.append((a[i : i + n], b[k : k + n]))
    return tuple(map(np.concatenate, zip(*pairs)))


def raw(data, channels, times):
    size = len(data) // 56

    def wire(name):
        offset, dtype = FIELDS[name]
        return np.ndarray((size,), dtype=dtype, buffer=data, offset=offset, strides=(56,))

    anchor = channels["ITOW"]
    a, b = source_order(anchor.values, wire("ITOW"))
    result = dict(dll=len(anchor.times), missing=len(anchor.times) - len(a), extra=size - len(b))
    if result["missing"] or result["extra"]:
        result["missing_indices"] = np.delete(np.arange(len(anchor.times)), a).tolist()
        result["extra_indices"] = np.delete(np.arange(size), b).tolist()
        # An extra row alone is never evidence of a recovery. Flag adjacent
        # byte-identical receiver payloads even when the logger word differs.
        result["replays"] = [
            i
            for i in result["extra_indices"]
            if any(
                data[i * 56 + 4 : i * 56 + 56] == data[j * 56 + 4 : j * 56 + 56]
                for j in (i - 1, i + 1)
                if 0 <= j < size
            )
        ]
    result["time_changes"] = int((abs(anchor.times[a] * 1000 - times[b]) > 1e-6).sum())
    changes = {}
    for name, ch in channels.items():
        if name in FIELDS:
            if not np.array_equal(ch.times, anchor.times):
                raise ValueError("different raw grids")
            values = ch.values[a]
            if name.startswith("ECEF"):
                values = np.rint(values * 100)
            changes[name] = int((values != wire(name)[b]).sum())
    return dict(result, changes=changes)


def recoveries(data, log, offset, row):
    """Review only DLL omissions. Count direct evidence, no estimates."""
    logger = np.frombuffer(data, dtype="<i4").reshape(-1, 14)

    def value(name, i):
        return log.channels[name][name][i].as_py()

    counts = Counter(estimates=0, corrected_logger=0, full=0, partial=0)
    for i in row.get("extra_indices", []):
        if i in row["replays"]:
            continue
        rec = data[i * 56 : i * 56 + 56]
        t = log.channels["GPS Speed"]["timecodes"][i].as_py() + offset
        counts["corrected_logger"] += int(t != logger[i, 0])
        if not 0 < i < len(logger) - 1 or value("GPS_Fix", i) != 3:
            continue
        prev, cur, nxt = logger[i - 1 : i + 2]
        if prev[0] != cur[0] or nxt[0] <= cur[0]:
            continue
        speed = value("GPS Speed", i)
        if rec[28] == 3 and rec[29] & 1 and prev[1] < cur[2] < nxt[1] and t == cur[1]:
            counts["estimates"] += int(np.isfinite(speed))
            if (value("GPS Latitude", i), value("GPS Longitude", i)) == (
                cur[9] / 1e7,
                cur[8] / 1e7,
            ):
                counts["partial"] += 1
        elif rec[14] == 3 and prev[1] < cur[1] < nxt[1] and np.isfinite(speed):
            if all(np.any(cur[4:7] != other[4:7]) for other in (prev, nxt)):
                counts["full"] += 1
    return counts


def audit(entry, root):
    result = dict(id=entry["id"])
    try:
        path = Path(entry["path"])
        if sha256(path.read_bytes()).hexdigest() != entry["sha256"]:
            raise ValueError("changed source")
        source = _decode_sequence(load_bytes(path))
        data, offset = source.gps_data, source.time_offset
        del source
        result.update(stream=sha256(data).hexdigest(), rows=len(data) // 56)
        binary = root / "dll" / (entry["id"] + ".bin")
        side = json.loads(binary.with_suffix(".json").read_text())
        result.update(mode=side["mode"], status=side["status"], errors=side.get("errors", []))
        fp = side["fingerprint"]
        if (
            fp["sha256"] != entry["sha256"]
            or fp["dll_sha256"] != NOVEMBER
            or fp["gps_sampling"] != "DLL default"
            or side["mode"] != "native"
        ):
            raise ValueError("wrong capture")
        if side["status"] == "rejected":
            return result
        failed = failed_raw_slots(side)
        if binary.stat().st_size != side["binary_bytes"]:
            raise ValueError("truncated capture")
        dll = read_dll_binary(binary)
        log = aim_xrk(str(path))
        channels = {c.name: c for i, c in enumerate(dll.gps_raw_channels) if i not in failed}
        result["unscored"] = sorted(FIELDS.keys() - channels.keys())
        if len(data) >= 56 and "ITOW" in channels:
            times = log.channels["GPS Speed"]["timecodes"].to_numpy()
            if len(times) != len(data) // 56:
                raise ValueError("unequal wire and public counts")
            result["raw"] = raw(data, channels, times)
            result["supported"] = recoveries(data, log, offset, result["raw"])
        result["grid"] = {}
        for c in dll.gps_derived_channels:
            name = GPS_DERIVED_NAME_MAP.get(c.name)
            if name in log.channels:
                row = compare_channel(c, log.channels[name], name, 1, derived=True)
                row.pop("position_value", None)
                for witness in ("first", "first_bad", "worst"):
                    row["aligned_value"].pop(witness, None)
                result["grid"][c.name] = dict(row, dll=len(c.times), unit=c.units)
        laps = (
            []
            if log.laps is None
            else [(r["start_time"], r["end_time"] - r["start_time"]) for r in log.laps.to_pylist()]
        )
        result["laps_equal"] = laps == [(round(s * 1000), round(d * 1000)) for s, d in dll.laps]
    except Exception as exc:
        result["error"] = type(exc).__name__
    return result


def summary(rows):
    counts = Counter(files=len(rows))
    for r in rows:
        counts["rows"] += r.get("rows", 0)
        counts["errors"] += "error" in r
        if "raw" in r:
            counts["scored"] += 1
            counts.update(r.get("supported", {}))
            counts.update({k: r["raw"][k] for k in ("dll", "missing", "extra", "time_changes")})
            counts.update(r["raw"]["changes"])
            counts["replays"] += len(r["raw"].get("replays", []))
    return counts


def totals(rows):
    # Prefer a scored copy for each stream. Keep rejected-only streams in coverage.
    unique = {r["stream"]: r for r in sorted(rows, key=lambda r: "raw" in r) if r.get("rows")}
    return dict(files=summary(rows), streams=summary(unique.values()))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("root", type=Path)
    parser.add_argument("--jobs", type=int, default=1)
    args = parser.parse_args()
    with ProcessPoolExecutor(args.jobs) as pool:
        rows = list(pool.map(audit, read_manifest(args.manifest), repeat(args.root)))
    for row in rows:
        print(json.dumps(row, allow_nan=False))
    print(json.dumps(totals(rows)))
