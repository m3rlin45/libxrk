"""V2/V3 (c) sample groups and sample times on hand-built streams (issue #196).

The streams are `synthetic_cases.expansion_placement`, `expansion_periods`
and `expansion_origins`; the rule is `spec.xrk_format._expansion_message`.
Every expected (session ms, value) list below is AiM's DLL's on the same
stream (MatLabXRK 2026 and 2018 builds, which agree), written out here, not
computed by any libxrk reader; except the channels in LIBXRK_ONLY, whose
period is not a whole number of ms (see there). Each list is checked on the
spec and both backends, and, when Wine and a DLL are installed, against the
DLL itself (the SRC-control variant of the file, `synthetic_cases.src_controls`).
"""

import functools

import numpy as np
import pytest

from spec.tests.conftest import (
    _dll_all_channel_samples,
    _dll_available,
    cython_aim_xrk,
    rust_aim_xrk,
)
from spec.tests.synthetic_cases import (
    expansion_origins,
    expansion_periods,
    expansion_placement,
    src_controls,
)
from spec.xrk_format import parse_xrk_bytes

BACKENDS = {"cython": cython_aim_xrk, "rust": rust_aim_xrk}

# {file name in synthetic_cases.inputs(): {channel: [(session ms, value)]}}.
# The Clock sample at logger 500 ms is session 0; expansion messages start at
# logger 1000 ms, session 500.
EXPECTED = {
    "expansion-placement.xrk": {
        # Two 2 ms cycles: base V2 + V3 + (dropped) +4 V2, then the +4 V2's
        # own group with the next V3, ...: V2 word 1, V3, V2 word 0 at T, T+2, T+4.
        "A real2": [
            (500, 11),
            (502, 20),
            (504, 10),
            (506, 31),
            (508, 30),
            (510, 41),
            (512, 50),
            (514, 40),
            (516, 61),
            (518, 60),
        ],
        # The same at 10 ms: later groups overlap and keep only later samples.
        "B real10": [(500, 11), (510, 20), (520, 10), (530, 40)],
        "C v3first": [(500, 11), (502, 5), (504, 10), (506, 31), (508, 30)],
        "D dupB": [(500, 11), (502, 30), (504, 10), (516, 41), (518, 40)],
        "E dupV3": [
            (500, 11),
            (502, 20),
            (504, 10),
            (506, 31),
            (508, 25),
            (510, 30),
            (512, 41),
            (514, 50),
            (516, 40),
            (518, 61),
            (520, 60),
        ],
        # A +4 V2 arriving while a base V2 is pending is dropped but completes it.
        "F noV3": [(500, 11), (502, 10), (510, 41), (512, 40)],
        "G equalT": [(500, 11), (510, 10), (520, 30), (540, 41), (550, 40)],
        "H regress": [(500, 11), (510, 10), (520, 30), (540, 41), (550, 40)],
        # Base-side fields never complete a group.
        "I baseonly": [],
        # Unfinished tails are dropped.
        "J tailB": [(500, 11), (502, 10)],
        "K tailV3": [(500, 11), (502, 10)],
        "L v3onbase": [(500, 11), (502, 20), (504, 10), (520, 41), (522, 50), (524, 40)],
        "M v3thenP": [(500, 11), (502, 5), (504, 10), (510, 21), (512, 20)],
        # int32: a group with a V3 is 6 bytes, no whole sample.
        "N p32": [(506, 0x0A090807), (516, 0x16151413)],
        "O p32noV3": [(500, 0x04030201), (510, 0x100F0E0D)],
        # uint8: V2 bytes 1-3, V3 bytes 0-1, V2 byte 0 (6 samples) per group.
        "P p8": [
            (500, 2),
            (502, 3),
            (504, 4),
            (506, 5),
            (508, 6),
            (510, 1),
            (512, 7),
            (514, 20),
            (516, 21),
            (518, 22),
            (520, 17),
            (522, 23),
            (524, 36),
            (526, 37),
            (528, 38),
            (530, 33),
            (532, 39),
            (534, 52),
            (536, 53),
            (538, 54),
            (540, 49),
            (542, 55),
        ],
        "R base8": [],
        "R base32": [],
        "T mid": [(500, 11), (502, 10), (504, 31), (506, 20), (508, 30), (510, 51), (512, 50)],
        # V3 on a single +4 field.
        "X orphV3": [
            (500, 11),
            (510, 10),
            (540, 31),
            (550, 20),
            (560, 30),
            (580, 51),
            (590, 40),
            (600, 50),
        ],
        # V3s on a +4 field with no V2 of its own.
        "Y BV3only": [(500, 11), (502, 20), (504, 10), (510, 31), (512, 40), (514, 30)],
    },
    "expansion-periods.xrk": {
        # 8-byte samples: no group fills one.
        "W8": [],
        "W8pair": [],
        # V1 and V2 share the channel's accumulator, in file order.
        "V1thenV2": [(500, 1), (510, 10), (520, 21), (530, 20), (560, 3), (570, 41), (580, 40)],
        "per1000": [(500, 11), (501, 10), (600, 31), (601, 20), (602, 30), (603, 51), (604, 50)],
        # Period 0: every sample of a group at T, only the first kept.
        "per0": [(500, 11), (600, 31), (601, 41), (603, 51)],
        "per20000": [(500, 11), (520, 10), (600, 31), (620, 20), (640, 30)],
        # LIBXRK_ONLY: the period truncated to whole ms (2, 0, 1, 0).
        "per2500": [(500, 11), (502, 10), (600, 31), (602, 20), (604, 30), (605, 50)],
        "per500": [(500, 11), (600, 31), (601, 41), (603, 51)],
        "per1500": [(500, 11), (501, 10), (600, 31), (601, 20), (602, 30), (603, 51), (604, 50)],
        "per999": [(500, 11), (600, 31), (601, 41), (603, 51)],
    },
    # No other data: the session starts at the first kept expansion sample.
    # A V2 that yields no kept sample is no origin candidate; a base V2
    # completed by a later +4 V2 is.
    **{
        f"expansion-origin-{case}.xrk": {
            "Orig": [(0, 11), (2, 10), (10, 21), (12, 20)],
            "Dropped": [],
        }
        for case in ("v2-first", "dropped-base-first", "regressing-later", "unresolved-first")
    },
    "expansion-origin-base-emitted-later.xrk": {
        "Orig": [(0, 2), (2, 1), (110, 21), (112, 20)],
        "Dropped": [],
    },
}

# Channels whose period is not a whole number of ms. The DLL times their
# samples in microseconds (per2500: 500, 502.5, 600, 602.5, 605, 605.5 with
# the values above); libxrk truncates the period to whole ms, as it does for
# M bursts (#147, #148). Their lists are libxrk's, written from the rule, and
# are not compared with the DLL.
LIBXRK_ONLY = {"per2500", "per500", "per1500", "per999"}
# int32 channels: the DLL returns their values rounded to float32.
INT32_CHANNELS = {"N p32", "O p32noV3"}


@functools.cache
def _inputs():
    origins = {f"expansion-origin-{k}.xrk": raw for k, raw in expansion_origins().items()}
    return {
        "expansion-placement.xrk": expansion_placement(),
        "expansion-periods.xrk": expansion_periods(),
        **origins,
    }


def _expected_rows(case):
    return {name: rows for name, rows in EXPECTED[case].items() if rows}


@pytest.mark.parametrize("case", EXPECTED)
def test_spec(case):
    """The spec's channel_timecodes() and channel_values() of every channel."""
    parsed = parse_xrk_bytes(_inputs()[case])
    names = {i: ch.name for i, ch in parsed.channels.items()}
    times, values = parsed.channel_timecodes(), parsed.channel_values()
    got = {
        names[i]: list(zip(times[i].tolist(), values[i].tolist()))
        for i in values
        if names[i] != "Clock" and len(values[i])
    }
    assert got == _expected_rows(case)


@pytest.mark.parametrize("backend_name", BACKENDS)
@pytest.mark.parametrize("case", EXPECTED)
def test_backend(case, backend_name):
    """Each backend's channel tables: timecodes and values of every channel."""
    log = BACKENDS[backend_name](_inputs()[case])
    got = {
        name: list(zip(table.column("timecodes").to_pylist(), table.column(name).to_pylist()))
        for name, table in log.channels.items()
        if name != "Clock" and table.num_rows
    }
    assert got == _expected_rows(case)


@functools.cache
def _dll_samples(case):
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory(prefix="libxrk-c-placement-") as tmp:
        path = Path(tmp) / case
        path.write_bytes(src_controls()[case])
        return _dll_all_channel_samples(path)


@pytest.mark.parametrize("case", EXPECTED)
def test_against_dll(case):
    """The DLL itself returns the expected samples (times and values)."""
    if not _dll_available():
        pytest.skip("AIM DLL or Wine not available")
    dll = _dll_samples(case)
    for name, rows in EXPECTED[case].items():
        if name in LIBXRK_ONLY:
            continue
        assert name in dll, f"the DLL has no channel {name!r}"
        times = np.rint(np.asarray(dll[name]["t_ms"], dtype=np.float64)).astype(np.int64)
        values = np.asarray(dll[name]["v"], dtype=np.float64)
        expected = np.asarray([v for _, v in rows], dtype=np.float64)
        if name in INT32_CHANNELS:
            values, expected = values.astype(np.float32), expected.astype(np.float32)
        assert times.tolist() == [t for t, _ in rows], name
        assert np.array_equal(values, expected), f"{name}: {values.tolist()}"
