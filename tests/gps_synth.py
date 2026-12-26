"""GPS material for tests of the shared GPS pipeline (``libxrk._aim_xrk_rs.process_gps``).

Two sources: synthetic 56-byte NAV-SOL records built field by field, and the
raw GPS/GNFI/TRK frames lifted straight out of a shipped fixture with
``xrk_patch.frames`` -- no parser involved, so a test of the pipeline does
not depend on either backend.
"""

from __future__ import annotations

import struct
from pathlib import Path

from . import xrk_patch

GPS_RECORD_SIZE = 56
GNFI_RECORD_SIZE = 32

# ECEF position [cm] of the SFJ fixture's first record: Fuji Speedway,
# 35.3725327 N, 138.9275985 E, 644.161 m.
FUJI_ECEF_CM = (-392_555_554, 342_115_191, 367_201_827)
FUJI_LLA = (35.3725327, 138.9275985, 644.1614)


def gps_record(
    timecode: int,
    *,
    ecef_cm: tuple[int, int, int] = (637_813_700, 0, 0),
    vel_cms: tuple[int, int, int] = (0, 0, 0),
    fix: int = 3,
    nsat: int = 12,
    pacc_cm: int = 100,
    sacc_cms: int = 50,
    pdop: int = 150,
    itow: int = 0,
    week: int = 0,
) -> bytes:
    """One well-formed GPS record (4-byte logger timecode + 52-byte NAV-SOL).

    Defaults: a 3D fix at ECEF (6378137 m, 0, 0) -- the equator at the prime
    meridian -- stationary, 12 satellites, pDOP 1.50, 1 m / 0.5 m/s accuracies.
    """
    r = bytearray(GPS_RECORD_SIZE)
    struct.pack_into("<i", r, 0, timecode)
    struct.pack_into("<I", r, 4, itow)
    struct.pack_into("<H", r, 12, week)
    r[14] = fix
    struct.pack_into("<iii", r, 16, *ecef_cm)
    struct.pack_into("<I", r, 28, pacc_cm)
    struct.pack_into("<iii", r, 32, *vel_cms)
    struct.pack_into("<I", r, 44, sacc_cms)
    struct.pack_into("<H", r, 48, pdop)
    r[51] = nsat
    return bytes(r)


def records(timecodes, **fields) -> bytes:
    """Concatenated records at ``timecodes``, all with the same ``fields``."""
    return b"".join(gps_record(t, **fields) for t in timecodes)


def gnfi_records(timecodes) -> bytes:
    """Concatenated 32-byte GNFI records carrying ``timecodes``."""
    out = bytearray()
    for t in timecodes:
        rec = bytearray(GNFI_RECORD_SIZE)
        struct.pack_into("<i", rec, 0, t)
        out += rec
    return bytes(out)


def fixture_material(path: Path) -> dict:
    """Raw GPS material of a fixture, read from its frames (no parser).

    Returns ``{"gps_data", "gnfi_data", "start_finish"}``: the GPS/GPS1 and
    GNFI payloads concatenated in file order, and the TRK start/finish
    (latitude, longitude) in degrees (int32 1e-7 deg at TRK payload [36:44]).
    """
    data = xrk_patch.load_bytes(path)
    gps = bytearray()
    gnfi = bytearray()
    trk = None
    for f in xrk_patch.frames(data):
        if f["tok"] in ("GPS", "GPS1"):
            gps += data[f["pstart"] : f["pend"]]
        elif f["tok"] == "GNFI":
            gnfi += data[f["pstart"] : f["pend"]]
        elif f["tok"] == "TRK":
            trk = f
    start_finish = None
    if trk is not None:
        lat, lon = struct.unpack_from("<ii", data, trk["pstart"] + 36)
        start_finish = (lat / 1e7, lon / 1e7)
    return {"gps_data": bytes(gps), "gnfi_data": bytes(gnfi), "start_finish": start_finish}


def controls() -> dict[str, bytes]:
    """Independent 25 Hz controls for the November DLL audit (#197)."""

    # GPS week 2200, 2022-03-06 01:00:00 UTC. At epoch 1 the position
    # is (-30°, 60°, 100 m), moving north at approximately 10 m/s.
    def sol(t, epoch, vz=866):
        step = epoch - 1
        return gps_record(
            t,
            week=2200,
            itow=3618000 + 40 * epoch,
            ecef_cm=(276417162 + 10 * step, 478768569 + 17 * step, -317042374 + 35 * step),
            vel_cms=(250, 433, vz),
        )

    def mixed(itow=3618040, fix=3):
        # Duplicate logger word, embedded logger word, NAV-PVT through vAcc.
        return (
            struct.pack("<iiIH6BIi", 1000, 1040, itow, 2022, 3, 6, 1, 0, 0, 7, 25, 40000000)
            + bytes([fix, int(fix == 3), 0, 14])
            + struct.pack("<iiiiII", 600000000, -300000000, 100000, 82000, 700, 1100)
        )

    a, b, c = sol(1000, 0), sol(1040, 1), sol(1080, 2)
    return {
        "mixed": a + mixed() + c,
        "duplicate": a + sol(1040, 1, 867) + sol(1040, 2, 868) + sol(1080, 3, 869),
        "replay": a + b + b + c,
        "no_fix": a + mixed(fix=0) + c,
        "reset": a + b + sol(0, 2) + sol(40, 3),
        "ambiguous": a + mixed(itow=3618080) + c,
    }
