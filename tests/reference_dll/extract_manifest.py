#!/usr/bin/env python3
"""Run the AIM DLL against a JSONL manifest without modifying any source file."""

from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import zlib


REFERENCE_DIR = Path(__file__).resolve().parent
EXTRACTOR = REFERENCE_DIR / "wine_exhaustive_extract.py"
CHUNK_SIZE = 1024 * 1024


def read_manifest(path):
    records = []
    seen = set()
    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        record = json.loads(line)
        file_id = record["id"]
        if not re.fullmatch(r"[A-Za-z0-9_-]+", file_id) or file_id in seen:
            raise ValueError(f"{path}:{line_number}: invalid or duplicate id {file_id!r}")
        if not re.fullmatch(r"[0-9a-f]{64}", record["sha256"]):
            raise ValueError(f"{path}:{line_number}: invalid SHA-256")
        source = Path(record["path"])
        if not source.is_absolute() or source.suffix.lower() not in {".xrk", ".xrz"}:
            raise ValueError(f"{path}:{line_number}: expected absolute XRK or XRZ path")
        seen.add(file_id)
        records.append(record)
    return records


def copy_and_verify(source, destination, expected_hash):
    digest = sha256()
    with source.open("rb") as src, destination.open("wb") as dst:
        while data := src.read(CHUNK_SIZE):
            digest.update(data)
            dst.write(data)
    if digest.hexdigest() != expected_hash:
        raise ValueError("copied input does not match manifest SHA-256")


def decompress_xrz(source, destination):
    """Decompress a complete zlib stream for an explicitly labelled fallback."""
    decoder = zlib.decompressobj()
    digest = sha256()
    with source.open("rb") as src, destination.open("wb") as dst:
        while data := src.read(CHUNK_SIZE):
            decoded = decoder.decompress(data)
            dst.write(decoded)
            digest.update(decoded)
            if decoder.eof:
                return digest.hexdigest()
    raise ValueError("XRZ zlib stream ended before its checksum")


def windows_path(path):
    return f"Z:{path.resolve()}"


def run_wine(args, env, source, binary, lap_data):
    cmd = [
        str(args.wine),
        str(args.python.resolve()),
        windows_path(EXTRACTOR),
        windows_path(source),
        windows_path(binary),
        windows_path(args.dll),
    ]
    if args.gps_only:
        cmd.append("--gps-only")
    if args.per_lap:
        cmd.append(windows_path(lap_data))
    try:
        result = subprocess.run(
            cmd,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=args.timeout,
        )
    except subprocess.TimeoutExpired:
        return {"status": "timeout", "seconds": args.timeout}

    for line in reversed(result.stderr.splitlines()):
        if line.startswith('{"status":'):
            report = json.loads(line)
            if report["status"] == "rejected" or (
                result.returncode == 0
                and result.stdout.strip() == "OK"
                and binary.is_file()
                and (not args.per_lap or lap_data.is_file())
            ):
                return report
    return {
        "status": "error",
        "returncode": result.returncode,
        "stdout": result.stdout[-2000:],
        "stderr": result.stderr[-4000:],
    }


def extract_record(args, env, identity, record):
    file_id = record["id"]
    source = Path(record["path"])
    output = args.output
    report_path = output / f"{file_id}.json"
    binary_path = output / f"{file_id}.bin"
    lap_path = output / f"{file_id}.laps.bin"
    fingerprint = dict(identity, sha256=record["sha256"], suffix=source.suffix)
    if args.resume and report_path.is_file():
        try:
            old = json.loads(report_path.read_text(encoding="utf-8"))
            if (
                old["fingerprint"] == fingerprint
                and old["status"] == "ok"
                and old["binary_bytes"] == binary_path.stat().st_size
                and (not args.per_lap or old["lap_bytes"] == lap_path.stat().st_size)
            ):
                return file_id, old["status"]
        except (ValueError, OSError, KeyError):
            pass

    report_path.unlink(missing_ok=True)
    binary_path.unlink(missing_ok=True)
    lap_path.unlink(missing_ok=True)
    details = {"id": file_id, "fingerprint": fingerprint, "mode": "native"}
    with tempfile.TemporaryDirectory(prefix="libxrk-aim-", dir=output) as scratch:
        work = Path(scratch)
        native = work / f"{work.name}{source.suffix}"
        binary = work / "full.bin"
        lap_data = work / "laps.bin"
        try:
            if not str(native).isascii():
                raise ValueError("AIM DLL scratch input requires an ASCII output directory")
            copy_and_verify(source, native, record["sha256"])
            use_fallback = args.xrz_fallback and source.suffix.lower() == ".xrz"
            details.update(run_wine(args, env, native, binary, lap_data))
            if use_fallback and details["status"] in {"rejected", "error", "timeout"}:
                fallback_source = work / "source.xrz"
                fallback = work / "fallback.xrk"
                try:
                    copy_and_verify(source, fallback_source, record["sha256"])
                    payload = decompress_xrz(fallback_source, fallback)
                except (ValueError, zlib.error) as error:
                    details["fallback_error"] = str(error)
                else:
                    if "payload" in record and record["payload"] != payload:
                        raise ValueError("decompressed XRZ SHA-256 differs from manifest payload")
                    native_attempt = details
                    details = {
                        "id": file_id,
                        "fingerprint": fingerprint,
                        "mode": "decompressed_xrz",
                        "payload_sha256": payload,
                        "native_attempt": native_attempt,
                    }
                    binary.unlink(missing_ok=True)
                    lap_data.unlink(missing_ok=True)
                    details.update(run_wine(args, env, fallback, binary, lap_data))
            if details["status"] in {"ok", "partial"}:
                details["binary_bytes"] = binary.stat().st_size
                if args.per_lap:
                    details["lap_bytes"] = lap_data.stat().st_size
                    lap_data.replace(lap_path)
                binary.replace(binary_path)
        except (OSError, ValueError) as error:
            details.update(status="error", error=str(error))
        tmp_report = work / "report.json"
        tmp_report.write_text(json.dumps(details, separators=(",", ":")) + "\n", encoding="utf-8")
        tmp_report.replace(report_path)
    return file_id, details["status"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path, help="JSONL records with id, path, sha256")
    parser.add_argument("output", type=Path, help="ASCII path to a dedicated output directory")
    parser.add_argument("--wine", type=Path, default=Path("/usr/lib/wine/wine64"))
    parser.add_argument(
        "--python", type=Path, default=REFERENCE_DIR / ".setup/python-embed/python.exe"
    )
    parser.add_argument(
        "--dll", type=Path, default=REFERENCE_DIR / "MatLabXRK-2017-64-ReleaseU.dll"
    )
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--timeout", type=int, default=600, help="seconds per Wine invocation")
    parser.add_argument("--gps-only", action="store_true", help="skip regular channels")
    parser.add_argument("--per-lap", action="store_true", help="also save all per-lap queries")
    parser.add_argument(
        "--xrz-fallback", action="store_true", help="retry failed XRZ as its XRK payload"
    )
    parser.add_argument("--resume", action="store_true", help="reuse matching successful extracts")
    args = parser.parse_args()

    if args.workers < 1 or args.timeout < 1:
        parser.error("workers and timeout must be positive")
    for path in (args.wine, args.python, args.dll):
        if not path.is_file():
            parser.error(f"missing executable or DLL: {path}")

    records = read_manifest(args.manifest)
    args.output = args.output.resolve()
    args.output.mkdir(parents=True, exist_ok=True)
    identity = {
        "dll_sha256": sha256(args.dll.read_bytes()).hexdigest(),
        "extractor_sha256": sha256(EXTRACTOR.read_bytes()).hexdigest(),
        "per_lap": args.per_lap,
        "gps_only": args.gps_only,
        "gps_sampling": "DLL default",
        "xrz_fallback": args.xrz_fallback,
    }
    env = dict(os.environ, WINEDEBUG="-all", WINELOADER=str(args.wine.resolve()))
    statuses = Counter()
    with ThreadPoolExecutor(max_workers=args.workers) as executor:
        for file_id, status in executor.map(
            lambda record: extract_record(args, env, identity, record), records
        ):
            statuses[status] += 1
            print(f"{file_id} {status}", flush=True)
    print(json.dumps(statuses, sort_keys=True), flush=True)
    return int(statuses["ok"] != len(records))


if __name__ == "__main__":
    raise SystemExit(main())
