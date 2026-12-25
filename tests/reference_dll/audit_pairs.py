"""Compare XDLL exports to each parser. Never load untrusted pickle files."""

import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from hashlib import sha256
from itertools import repeat
import json
from pathlib import Path
import pickle
import warnings

import numpy as np

from libxrk import GPS_CHANNEL_NAMES
from libxrk._aim_xrk_cy import aim_xrk as cython
from libxrk._aim_xrk_rs import aim_xrk as rust
from tests.reference_dll.exhaustive_comparison import GPS_DERIVED_NAME_MAP, read_dll_binary

RAW = {"N Satellites": "GPS_Satellites", "ITOW": "GPS_ITOW", "Week N": "GPS_Week"}
DERIVED_SCALE = {
    "17b4b691f440432a2d35dec9b7a18bb62c9231f4401bf36697ad5e29354e650b": 1000,
    "a137bd447889f99d90fc34b7fc515edae5c4d2f95024c77d1a0c228abe4c3da4": 1,
}
META = {
    "vehicle": "Vehicle",
    "track": "Venue",
    "racer": "Driver",
    "championship": "Series",
    "venue_type": "Session",
}


def align(a, b):
    """Pair equal integer milliseconds in stable occurrence order, even after a reset."""
    if np.array_equal(a, b):
        return slice(None), slice(None)
    i, j = np.argsort(a, kind="stable"), np.argsort(b, kind="stable")
    x, y = a[i], b[j]
    starts = np.searchsorted(y, x)
    if len(x) > 1 and np.any(x[1:] == x[:-1]):
        starts += np.arange(len(x)) - np.searchsorted(x, x)
    k = np.flatnonzero(starts < len(y))
    k = k[x[k] == y[starts[k]]]
    return i[k], j[starts[k]]


def numeric(a, b):
    a, b = np.asarray(a, dtype="<f8"), np.asarray(b, dtype="<f8")
    bit = a.view("<u8") != b.view("<u8")
    count = int(bit.sum())
    if not count:
        return dict(bits=0, unequal=0, nonfinite=0, beyond=0, maximum=0.0)
    with np.errstate(invalid="ignore", over="ignore"):
        neq = (a != b) & ~(np.isnan(a) & np.isnan(b))
        finite = np.isfinite(a) & np.isfinite(b)
        delta = np.abs(a - b)
        bad = neq & (~finite | (delta > 1e-8 + 1e-5 * np.abs(a)))
        peak = np.where(finite, delta, 0.0)

    def witness(n):
        return [int(n), repr(float(a[n])), repr(float(b[n]))]

    return dict(
        bits=count,
        unequal=int(neq.sum()),
        nonfinite=int((neq & ~finite).sum()),
        beyond=int(bad.sum()),
        maximum=float(peak.max()),
        first=witness(bit.argmax()),
        worst=witness(peak.argmax()),
        first_bad=witness(bad.argmax()) if bad.any() else None,
    )


def align_grid(ms, t):
    """Allow 1 ns for conversion noise. Exclude genuinely fractional milliseconds."""
    nearest = np.rint(ms).astype(np.int64)
    delta = np.abs(ms - nearest)
    if np.any(delta > 1e-6):
        valid = np.flatnonzero(delta <= 1e-6)
        a, b = align(nearest[valid], t)
        return valid[a], b, delta
    a, b = align(nearest, t)
    return a, b, delta


def compare_channel(ch, table, name, scale, *, derived=False):
    t = table.column("timecodes").to_numpy()
    v = table.column(name).to_numpy()
    seconds = t / 1000.0
    times = ch.times / scale
    if not np.isfinite(times).all():
        raise ValueError("nonfinite DLL time")
    ms = times * 1000.0
    n = min(len(t), len(times))
    a, b, dt = align_grid(ms, t)
    different = np.abs(ms[:n] - t[:n]) > 1e-6
    shared = len(t) if isinstance(a, slice) else len(a)
    result = dict(
        lib=len(t),
        lib_unit=(table.schema.field(name).metadata or {}).get(b"units", b"").decode(),
        dtype=str(v.dtype),
        aligned=shared,
        off_grid=int((dt > 1e-6).sum()),
        max_fraction_ms=float(dt.max(initial=0)),
        time_bits=int((seconds[:n].view("<u8") != times[:n].view("<u8")).sum()),
        time_ms=int(different.sum()),
        max_shift_ms=float(np.max(np.abs(ms[:n] - t[:n]), initial=0)),
        aligned_value=numeric(ch.values[a], v[b]),
    )
    if shared:
        for key in ["first", "first_bad", "worst"]:
            if witness := result["aligned_value"].get(key):
                i = witness[0]
                witness.extend(
                    [
                        int(t[i if isinstance(b, slice) else b[i]]),
                        int(i if isinstance(a, slice) else a[i]),
                        int(i if isinstance(b, slice) else b[i]),
                    ]
                )
    if derived and len(times) > 1 and np.all(np.diff(times) > 0):
        # A secondary, directional diagnostic. Never count interpolation as exact.
        inside = (seconds >= times[0]) & (seconds <= times[-1])
        interpolated = np.interp(seconds[inside], times, ch.values)
        observed = v[inside].astype(float)
        finite = np.isfinite(interpolated) & np.isfinite(observed)
        err = abs(interpolated[finite] - observed[finite])
        result["interpolation"] = dict(
            covered=int(inside.sum()),
            finite=len(err),
            abs_sum=float(err.sum()),
            maximum=float(err.max(initial=0)),
            median=float(np.median(err)) if len(err) else None,
            p95=float(np.quantile(err, 0.95)) if len(err) else None,
            within_1e_6=int((err <= 1e-6).sum()),
            within_1e_3=int((err <= 1e-3).sum()),
            within_0_1=int((err <= 0.1).sum()),
        )
    if not isinstance(a, slice):
        result["position_value"] = numeric(ch.values[:n], v[:n])
        if result["time_ms"]:
            k = int(different.argmax())
            result["first_time"] = [k, float(ms[k]), int(t[k])]
    return result


def regular_targets(log, channels):
    """Resolve unique display aliases without consuming an exact match twice."""
    aliases: dict[str, list[str]] = {}
    has_gps = "GPS_ITOW" in log.channels
    for name in log.channels:
        if has_gps and name in GPS_CHANNEL_NAMES:
            continue
        base = name
        if has_gps and name.removesuffix(" dup 2") in GPS_CHANNEL_NAMES:
            base = name.removesuffix(" dup 2")
        aliases.setdefault(base.replace("_", " "), []).append(name)
    targets = []
    for ch in channels:
        base = ch.name.removesuffix(" (not logged)")
        candidates = aliases.get(base.replace("_", " "), [])
        if len(candidates) == 1:
            targets.append(candidates[0])
        elif has_gps and base in GPS_CHANNEL_NAMES:
            targets.append(f"{base} dup 2")
        else:
            targets.append(ch.name)
    return targets


def compare(log, dll, derived_scale=1000, failed_raw=None):
    rows = []
    used = set()
    for group, channels, lookup, scale in [
        ("regular", dll.regular_channels, None, 1),
        ("derived", dll.gps_derived_channels, GPS_DERIVED_NAME_MAP, derived_scale),
        ("raw", dll.gps_raw_channels, RAW, 1),
    ]:
        targets = (
            regular_targets(log, channels)
            if lookup is None
            else [lookup.get(c.name) for c in channels]
        )
        counts = Counter(targets)
        for index, (c, name) in enumerate(zip(channels, targets)):
            row = dict(
                group=group, index=index, name=c.name, unit=c.units, dll=c.sample_count, target=name
            )
            if group == "raw" and failed_raw and index in failed_raw:
                row["errors"] = failed_raw[index]
            elif name is not None and counts[name] > 1:
                row["ambiguous"] = True
            elif name in log.channels:
                used.add(name)
                row.update(
                    compare_channel(c, log.channels[name], name, scale, derived=group == "derived")
                )
            rows.append(row)
    lib_laps = (
        []
        if log.laps is None
        else [(r["start_time"], r["end_time"] - r["start_time"]) for r in log.laps.to_pylist()]
    )
    laps = [list(x) for x in dll.laps]
    return dict(
        channels=rows,
        only_lib={k: t.num_rows for k, t in log.channels.items() if k not in used},
        dll_laps=laps,
        lib_laps=lib_laps,
        metadata={k: [dll.metadata.get(k), log.metadata.get(v)] for k, v in META.items()},
        date=[log.metadata.get(k) for k in ("Log Date", "Log Time")],
    )


def raw_gps(log, dll, path, failed_raw):
    """Compare Construct NAV-SOL centimeters to DLL ECEF at public GPS times."""
    if "GPS Speed" not in log.channels or not dll.gps_raw_channels:
        return {}
    with path.open("rb") as f:
        data = pickle.load(f)["gps_input"]["gps_data"]
    t = log.channels["GPS Speed"]["timecodes"].to_numpy()
    assert len(data) == 56 * len(t)
    rows = {}
    for index, ch in enumerate(dll.gps_raw_channels):
        if index in failed_raw:
            continue
        for field, base in (("position", 16), ("velocity", 32)):
            for axis, letter in enumerate("XYZ"):
                if ch.name != f"ECEF {field}_{letter}":
                    continue
                v = np.ndarray(
                    (len(t),), dtype="<i4", buffer=data, offset=base + 4 * axis, strides=(56,)
                )
                a, b, _ = align_grid(ch.times * 1000, t)
                aligned = ch.values[a]
                # Keep both exact doubles and the wire's 1 cm resolution.
                rows[ch.name] = dict(
                    dll=len(ch.times),
                    lib=len(t),
                    aligned=len(aligned),
                    value=numeric(aligned, v[b] / 100.0),
                    cm_mismatches=int((np.rint(aligned * 100) != v[b]).sum()),
                )
    return rows


def failed_raw_slots(sidecar):
    """Validate capture status and identify failed whole-session raw GPS slots."""
    if sidecar["status"] == "ok":
        return {}
    if sidecar["status"] != "partial" or not sidecar["errors"]:
        raise ValueError(f"Incomplete DLL capture: {sidecar['status']}")
    failures: dict[int, list[dict]] = {}
    for error in sidecar["errors"]:
        if (
            error["api"] in {"get_GPS_channels_count", "get_GPS_raw_channels_count"}
            and error["result"] == -3
        ):
            # The extractor writes an empty group for unavailable GPS.
            continue
        if error["api"].startswith("get_lap_GPS_raw_channel_"):
            # Per-lap data does not participate in whole-session comparisons.
            continue
        if not error["api"].startswith("get_GPS_raw_channel_") or "channel" not in error:
            raise ValueError(f"Incomplete DLL capture: {error}")
        failures.setdefault(error["channel"], []).append(error)
    return failures


def process(entry, root):
    key = entry["id"]
    binary = root / "dll" / (key + ".bin")
    result = {}
    sidecar = json.loads(binary.with_suffix(".json").read_text())
    failed_raw = failed_raw_slots(sidecar)
    if (
        sidecar["fingerprint"]["sha256"] != entry["sha256"]
        or sidecar["binary_bytes"] != binary.stat().st_size
    ):
        raise ValueError(f"Stale DLL output for {key}")
    derived_scale = DERIVED_SCALE[sidecar["fingerprint"]["dll_sha256"]]
    dll = read_dll_binary(binary)
    path = Path(entry["path"])
    if sha256(path.read_bytes()).hexdigest() != entry["sha256"]:
        raise ValueError(f"Input changed for {key}")
    core = root / "core" / (key + ".json")
    audit = json.loads(core.read_text())
    if audit.get("input_error") or audit["input"].get("sha256") != entry["sha256"]:
        raise ValueError(f"Bad input or stale parser report for {key}")
    states = audit["parsers"]
    for label, parser in [("cython", cython), ("rust", rust), ("construct", None)]:
        if states.get(label, {}).get("status") == "error":
            result[label] = {"error": states[label]["error"]}
            continue
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                if parser is None:
                    with (root / "spec" / (key + ".pkl")).open("rb") as f:
                        log = pickle.load(f)
                else:
                    log = parser(str(path))
            result[label] = compare(log, dll, derived_scale, failed_raw)
            if parser is None:
                result[label]["ecef"] = raw_gps(
                    log, dll, root / "spec" / (key + ".gps-input.pkl"), failed_raw
                )
            del log
        except Exception as exc:
            result[label] = {"error": repr(exc)}
    target = root / "comparisons" / (key + ".json")
    temp = target.with_suffix(".tmp")
    temp.write_text(json.dumps(result, allow_nan=False))
    temp.replace(target)
    return key, {k: v["error"] for k, v in result.items() if "error" in v}


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("manifest", type=Path)
    ap.add_argument("root", type=Path)
    ap.add_argument("--jobs", type=int, default=1)
    args = ap.parse_args()
    entries = [json.loads(line) for line in args.manifest.read_text().splitlines()]
    (args.root / "comparisons").mkdir(parents=True, exist_ok=True)
    ids = [e["id"] for e in entries]
    if len(set(ids)) != len(ids) or any(not k or Path(k).name != k for k in ids):
        ap.error("ids must be unique nonempty path components")
    with ProcessPoolExecutor(args.jobs) as pool:
        for outcome in pool.map(process, entries, repeat(args.root)):
            print(outcome, flush=True)
