"""Inventory XRK and XRZ inputs in root order, grouping only exact copies."""

import argparse
import hashlib
import json
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


def fingerprint(path: Path):
    data = path.read_bytes()
    compressed = data[:2] in (b"x\x01", b"x\x5e", b"x\x9c", b"x\xda")
    decoder = zlib.decompressobj()
    error = None
    try:
        raw = decoder.decompress(data) if compressed else data
    except zlib.error as exc:
        # Keep damaged inputs in the inventory so all four readers can try them.
        raw = None
        error = str(exc)
    return dict(
        path=str(path.resolve()),
        sha256=hashlib.sha256(data).hexdigest(),
        payload=hashlib.sha256(raw).hexdigest() if raw is not None else None,
        zlib_error=error,
        size=len(data),
        raw_size=len(raw) if raw is not None else None,
        zlib_eof=decoder.eof if compressed else None,
        trailing=len(decoder.unused_data),
    )


def inventory(roots):
    paths = [
        path
        for root in roots
        for path in sorted(root.rglob("*"))
        if path.suffix.lower() in (".xrk", ".xrz") and path.is_file()
    ]
    rows: dict[str, dict] = {}
    with ThreadPoolExecutor(8) as pool:
        for row in pool.map(fingerprint, paths):
            key = row["sha256"]
            if key in rows:
                rows[key]["aliases"].append(row["path"])
            else:
                rows[key] = dict(id=f"f{len(rows):04d}", aliases=[], **row)
    return rows.values()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("roots", nargs="+", type=Path)
    for item in inventory(parser.parse_args().roots):
        print(json.dumps(item))
