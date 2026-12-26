"""V2/V3 (c channel_field -> channel resolution (#195) and sample timing (#196).

A V2/V3 expansion message's 16-bit channel_field encodes the CHS index of the
channel it carries, as `(channel_field & 0x0FFF) >> 3`, and resolves whenever
that CHS exists (`spec.xrk_format.expansion_channel_index`). Its payload is
a fragment of a sample group of that channel (`spec.xrk_format._expansion_message`,
`expansion_group_samples`). The readers used to assign the fields to
channels by position instead (fields sorted against CHS channels sorted by
hardware_ref and source_channel_id), which swapped LateralAcc and InlineAcc
on the issue68 and issue84 loggers, whose source IDs run 21, 20, 22 in CHS
order; and they placed the samples 2 ms apart, 4 ms early, by a priority
table (#196).

Three kinds of check, kept apart on purpose:

* Synthetic streams (`synthetic_cases.expansion_reordered_ids`,
  `expansion_missing_chs`, `expansion_sample_sizes`, `expansion_cases`)
  with hand-written expected channels, times and values, which are AiM's
  DLL's on the same streams, run through the spec, both compiled backends
  and, when installed, the DLL. More layouts are in test_c_placement.py.
* AiM expectations on the real fixtures: the row count and SHA-256 of every
  expansion stream's complete (session ms, value) arrays, and of the
  horizontal axes' values, from AiM's MatLabXRK DLL (#195, #196). These are
  independent of every libxrk reader, so they fail even if the spec, Cython
  and Rust share a mistake; when Wine and the DLL are installed, the streams
  are also compared with the DLL's own arrays.
* Pins of libxrk's own output for the V1 rate gyros, which these fixes must
  not change. These are NOT AiM expectations.
"""

import functools
import hashlib

import numpy as np
import pytest

from spec.tests.conftest import (
    ISSUE68_XRZ,
    ISSUE84_XRZ,
    _dll_all_channel_samples,
    _dll_available,
    _dll_channel_samples,
    cython_aim_xrk,
    rust_aim_xrk,
)
from spec.tests.synthetic_cases import (
    expansion_cases,
    expansion_missing_chs,
    expansion_reordered_ids,
    expansion_sample_sizes,
    src_controls,
)
from spec.xrk_format import parse_xrk_bytes


def _values_sha256(values):
    """SHA-256 of the ordered values widened to little-endian float64 (issue #195)."""
    return hashlib.sha256(np.asarray(values, dtype="<f8").tobytes()).hexdigest()


def _timecodes_sha256(timecodes):
    return hashlib.sha256(np.asarray(timecodes, dtype="<i8").tobytes()).hexdigest()


def _fingerprint(ms, values):
    """(rows, SHA-256 of the "<i8" ms then the "<f8" values), as in issue #196."""
    digest = hashlib.sha256(np.asarray(ms, dtype="<i8").tobytes())
    digest.update(np.asarray(values, dtype="<f8").tobytes())
    return len(ms), digest.hexdigest()


def _chs_index(parsed, name):
    (index,) = [i for i, ch in parsed.channels.items() if ch.name == name]
    return index


def _spec_samples(parsed, index):
    """The spec's (session ms, value) arrays for one channel."""
    return parsed.channel_timecodes()[index], parsed.channel_values()[index]


def _spec_ordered_values(parsed, index):
    """The spec's values for one channel, in time order."""
    return _spec_samples(parsed, index)[1].tolist()


# ---------------------------------------------------------------------------
# Synthetic streams
# ---------------------------------------------------------------------------

# Expected output: {name: (build, field -> channel map entries,
# {channel: [(session ms, value)]})}. The session clock starts at the (S
# sample at 500 ms. Every time and value is AiM's DLL's on the same stream
# (MatLabXRK 2026 and 2018 builds, issue #196), written out here; the DLL
# returns int32 values rounded to float32, libxrk keeps them exact.
SYNTHETIC = {
    "reordered-ids": (
        expansion_reordered_ids,
        {0x1010: 2, 0x1014: 2, 0x1018: 3, 0x101C: 3, 0x102C: 5, 0x1034: 6, 0x103C: 7},
        {
            # Base V2 + V3 (V2 word 1, V3, V2 word 0), then the +4 V2's group.
            "Pot A": [(500, 11), (502, 12), (504, 10), (506, 14), (508, 13)],
            # The +4 V2 is dropped (a V2 is pending) but completes the base's.
            "Pot B": [(500, 21), (502, 20)],
            # 10 ms: the second V2's first sample repeats 510 and is dropped.
            "Lateral": [(500, 0.5), (510, 0.25), (520, 0.75)],
            "Inline": [(520, -3), (530, -2)],
            "Vertical": [(530, -1.25), (540, -1)],
        },
    ),
    "missing-chs": (
        expansion_missing_chs,
        {0x1018: 3, 0x101C: 3, 0x102C: 5, 0x103C: 7, 0x1044: 8},
        {
            "Pot B": [(500, 21), (502, 20)],
            "Lateral": [(500, 0.5), (510, 0.25), (520, 0.75)],
            "Vertical": [(530, -1.25), (540, -1)],
            # An int16 channel: the payload's float16 7.0 and 8.0 read as int16.
            "Counter": [(540, 18432), (550, 18176)],
        },
    ),
    "sample-sizes": (
        expansion_sample_sizes,
        {
            0x1014: 2,
            0x101C: 3,
            0x1024: 4,
            0x102C: 5,
            0x1034: 6,
            0x103C: 7,
            0x1040: 8,
            0x1044: 8,
            0x1048: 9,
            0x104C: 9,
            0x1050: 10,
            0x1054: 10,
        },
        {
            # +4-side V2 with k samples: s1 .. s(k-1), s0 at T, T+10, ...
            "O8": [
                (1000, 18),
                (1010, 19),
                (1020, 20),
                (1030, 17),
                (1040, 34),
                (1050, 35),
                (1060, 36),
                (1070, 33),
            ],
            "O16": [(1100, 5139), (1110, 4625), (1140, 9251), (1150, 8737)],
            "OU16": [(1200, 5139), (1210, 4625), (1240, 9251), (1250, 8737)],
            "O32": [(1300, 336794129), (1340, 606282273)],
            "OF32": [(1400, 7.425166366716395e-27), (1440, 3.537389913107495e-17)],
            "OF16": [
                (1500, 0.0009946823120117188),
                (1510, 0.0007405281066894531),
                (1540, 0.0161590576171875),
                (1550, 0.01197052001953125),
            ],
            # uint8 pair: base V2 01 02 03 04 + V3 05 06 is 02 03 04 05 06 01 at
            # 500..510; the +4 V2's group 08 09 0a 07 at 506..512 keeps only 07;
            # the second V3 and base V2 are never completed.
            "P8": [(500, 2), (502, 3), (504, 4), (506, 5), (508, 6), (510, 1), (512, 7)],
            # int16 pair: V2 word 1, V3, V2 word 0, then the +4 V2's group.
            "P16": [(600, 1027), (602, 1541), (604, 513), (606, 2569), (608, 2055)],
            # int32 pair: base V2 + V3 is 6 bytes, no whole sample; the +4 V2
            # alone is one.
            "P32": [(706, 168364039)],
        },
    ),
}
UNRESOLVED_FIELDS = {
    "reordered-ids": set(),
    "missing-chs": {0x1010, 0x1014, 0x1034},
    "sample-sizes": set(),
}
# Value column types (Arrow): float16 unless stated.
VALUE_TYPES = {
    "Counter": "int16",
    "O8": "uint8",
    "O16": "int16",
    "OU16": "uint16",
    "O32": "int32",
    "OF32": "float",
    "P8": "uint8",
    "P16": "int16",
    "P32": "int32",
}
BACKENDS = {"cython": cython_aim_xrk, "rust": rust_aim_xrk}


@pytest.mark.parametrize("case", SYNTHETIC)
class TestSyntheticResolution:
    """Field resolution on hand-built streams, in the spec and both backends."""

    def test_spec_channel_map(self, case):
        build, expected_map, _ = SYNTHETIC[case]
        parsed = parse_xrk_bytes(build())
        assert parsed.expansion_channel_map == expected_map

    def test_spec_message_channels(self, case):
        """Every V2/V3 message carries its field's channel, or -1 when unresolved."""
        build, expected_map, _ = SYNTHETIC[case]
        parsed = parse_xrk_bytes(build())
        seen = set()
        for m in parsed.data_messages():
            if m.msg_type != "c" or m.parsed["variant"] == "V1":
                continue
            field = m.parsed["channel_field"]
            seen.add(field)
            assert m.parsed["channel_index"] == expected_map.get(field, -1), hex(field)
        assert seen - set(expected_map) == UNRESOLVED_FIELDS[case]

    def test_spec_samples(self, case):
        """The spec's streams give each channel its own times and values."""
        build, _, expected = SYNTHETIC[case]
        parsed = parse_xrk_bytes(build())
        indices = {_chs_index(parsed, name) for name in expected}
        assert set(parsed.streams) - {0} == indices
        for name, samples in expected.items():
            times, values = _spec_samples(parsed, _chs_index(parsed, name))
            assert times.tolist() == [t for t, _ in samples], name
            assert values.tolist() == [v for _, v in samples], name

    @pytest.mark.parametrize("backend_name", BACKENDS)
    def test_backend_channels(self, case, backend_name):
        """Values and timecodes per channel; no channel for an unresolved field."""
        build, _, expected = SYNTHETIC[case]
        log = BACKENDS[backend_name](build())
        expansion = set(log.channels) - {"Clock"}
        assert expansion == set(expected)
        for name, samples in expected.items():
            table = log.channels[name]
            assert str(table.schema.field(name).type) == VALUE_TYPES.get(name, "halffloat")
            assert table.column("timecodes").to_pylist() == [t for t, _ in samples], name
            assert table.column(name).to_pylist() == [v for _, v in samples], name


# int32 channels of the synthetic streams: the DLL rounds their values to float32.
INT32_CHANNELS = {"O32", "P32"}


@functools.cache
def _dll_synthetic(name):
    """The DLL's samples of every channel of synthetic input `name`.

    The DLL reads the stream with AiM's SRC frame inserted
    (`synthetic_cases.src_controls`), the readers the plain stream: the 2026
    DLL rejects the standalone stream, and the 2018 DLL returns the same
    samples for both.
    """
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory(prefix="libxrk-c-resolution-") as tmp:
        path = Path(tmp) / name
        path.write_bytes(src_controls()[name])
        return _dll_all_channel_samples(path)


def _check_synthetic_against_dll(name, expected):
    if not _dll_available():
        pytest.skip("AIM DLL or Wine not available")
    dll = _dll_synthetic(name)
    assert set(dll) - {"Clock"} >= set(expected)
    for channel, samples in expected.items():
        times = np.rint(np.asarray(dll[channel]["t_ms"], dtype="<f8")).astype("<i8")
        values = np.asarray(dll[channel]["v"], dtype="<f8")
        ours = np.asarray([v for _, v in samples], dtype="<f8")
        if channel in INT32_CHANNELS:
            values, ours = values.astype("<f4"), ours.astype("<f4")
        assert times.tolist() == [t for t, _ in samples], channel
        assert np.array_equal(values, ours), f"{channel}: DLL {values.tolist()}"


@pytest.mark.parametrize("case", SYNTHETIC)
def test_synthetic_against_dll(case):
    """The DLL returns SYNTHETIC's times and values, so they are AiM's."""
    _check_synthetic_against_dll(f"expansion-{case}.xrk", SYNTHETIC[case][2])


class TestAuditExpansionCase:
    """`expansion.xrk`, the DLL audit's V2/V3 input, still reaches its channels.

    Its fields used to be arbitrary (0x100, 0x104, 0x101), which the positional
    rule accepted. Under the encoded-index rule they named a CHS index the
    stream does not have, so every V2/V3 sample was dropped and the case
    checked nothing. The fields now encode the Pot and Accel indices. The
    expected samples are AiM's DLL's on this stream (both builds): the V3
    that comes first joins the base V2's group and the next V3 is dropped;
    the +4 V2 is its own group; the last V3 and base V2 are never completed.
    There is no other data message, so the session clock starts at the
    first kept sample, 1000 ms.
    """

    EXPECTED = {
        "Pot": [(0, 2), (2, 99), (4, 1), (7, 5), (9, 4)],
        "Accel": [(10, 8), (20, 7)],
        "Legacy": [(11, 11)],
    }

    def test_spec_channel_map(self):
        parsed = parse_xrk_bytes(expansion_cases())
        assert parsed.expansion_channel_map == {0x1000: 0, 0x1004: 0, 0x100C: 1}

    def test_spec_samples(self):
        parsed = parse_xrk_bytes(expansion_cases())
        for name, samples in self.EXPECTED.items():
            times, values = _spec_samples(parsed, _chs_index(parsed, name))
            assert list(zip(times.tolist(), values.tolist())) == samples, name

    def test_against_dll(self):
        _check_synthetic_against_dll("expansion.xrk", self.EXPECTED)

    @pytest.mark.parametrize("backend_name", BACKENDS)
    def test_backend_channels(self, backend_name):
        log = BACKENDS[backend_name](expansion_cases())
        assert set(log.channels) == set(self.EXPECTED)
        for name, samples in self.EXPECTED.items():
            table = log.channels[name]
            assert table.column("timecodes").to_pylist() == [t for t, _ in samples], name
            assert table.column(name).to_pylist() == [v for _, v in samples], name


# ---------------------------------------------------------------------------
# Real fixtures: AiM expectations (independent of every libxrk reader)
# ---------------------------------------------------------------------------

# AiM's DLL (MatLabXRK-2022-64-ReleaseU.dll built Nov 25 2026; the 2018 DLL
# agrees) on every expansion stream: (rows, SHA-256) of the complete ordered
# session ms (np.rint of the DLL's seconds * 1000) as "<i8", then the values
# widened to "<f8" (issue #196). libxrk's side is its public integer ms, with
# the session clock from the parse (time_offset), nothing fitted.
AIM_FINGERPRINTS = {
    "issue68": {
        "LR_Shock_Pot": (
            213385,
            "1a843d9f48af473bcd2059f1280cda95457d4c45ea1a742da3b775510302d9ab",
        ),
        "RR_Shock_Pot": (
            213385,
            "4647c3109d2fdb86dd6315f77510a3329199963ce8d57eca2a9e430001c68489",
        ),
        "LateralAcc": (43472, "efdff379ed9b23b0a8d7eed9c5bf36e5fb17254b7d5d0b54027941c91187907a"),
        "InlineAcc": (43472, "fa507f089eae269a55531f8877939e1f4b60fae1e6b757b6536f6c74f6e3f477"),
        "VerticalAc": (43472, "aae5925122a247683e753cb41230452212bd2243b91e8acdf39cd8b5e89df9e3"),
        "LF_Shock_Pot": (
            213395,
            "1317fdd791c2faf37c0a506d5f47a532071ab7500458b1c63f1d836e8439add1",
        ),
        "RF_Shock_Pot": (
            213395,
            "695395d5826c6551c4b83449e92f4d06549c4de2f924303694f538a652f765d6",
        ),
    },
    "issue84": {
        "LR_Shock_Pot": (
            118185,
            "cd1b0229b233528d64cf2a2960558946d9cf146848ce26d122c298e828751624",
        ),
        "RR_Shock_Pot": (
            118185,
            "78cfbf616149d8189bbf2645b87774238f6af52da8390d9249ac66ddc9c23ee7",
        ),
        "LateralAcc": (24086, "81575174a5462d184da45f54ab562849a5a795d3d5d48d77420b992c8efac7f6"),
        "InlineAcc": (24086, "b1e2764868d035d3ea9458355b8bb0255d8d4ed9c17d451e299ed3bfd639589f"),
        "VerticalAc": (24084, "9e3efc18e838690e1677f593a454e9f4e81ac189499ee788e3e36e9b3912a1f9"),
        "LF_Shock_Pot": (
            118162,
            "2afa35c750b0a25a3437cdadd0144503b581285c33bf581097eef27be6bd2adf",
        ),
        "RF_Shock_Pot": (
            118160,
            "daddd733788de40181cd9e673af8f0a306fd444567449f836590aa64cfdf47ef",
        ),
    },
}
# The session origin both fixtures' clocks start from: the first LAP's
# end_time - duration, in logger ms. AiM's times above are relative to it.
SESSION_ORIGIN = {"issue68": 1_365_262, "issue84": 909_439}
# SHA-256 of the complete ordered values, widened to "<f8", in AiM DLL order
# (issue #195; the values alone, kept apart from the timing above).
AIM_VALUE_SHA256 = {
    "issue68": {
        "LateralAcc": "26d9812b5281f2aea33c040eb96ab41aee087e8ebab4ce3f37f816ef089294bf",
        "InlineAcc": "3849dfe6df323ab391c3ccb34d3acd118585d477ef97182fba14ab794b9ef51f",
    },
    "issue84": {
        "LateralAcc": "84fcd9beaa0a95d4cc2707edaac3fc3d46a040599c8c7852b6d7f20fc4610d78",
        "InlineAcc": "faab513855d75a333e205724a813a4ee0b1539079cd52c0596adbe07cfb8b6d7",
    },
}
# The first two samples AiM returns on #68 (issue #196's table).
AIM_FIRST_SAMPLES_68 = {
    "LateralAcc": [(3302, 0.1553955078125), (3312, 0.16015625)],
    "InlineAcc": [(3302, 0.47705078125), (3312, 0.485595703125)],
    "VerticalAc": [(3302, -1.02734375), (3312, -1.029296875)],
    "LR_Shock_Pot": [(3303, 4.375), (3305, 4.52734375)],
}
# The wire field that carries each accelerometer on both loggers. This table
# states the observed fact the AiM hashes confirm (0x12ac's values are
# LateralAcc's in AiM); it is written out, not computed from the spec's rule.
ACCEL_FIELDS = {"LateralAcc": 0x12AC, "InlineAcc": 0x12B4, "VerticalAc": 0x12BC}


def _check_against_aim(samples, fixture):
    """`samples(name)` -> (session ms, values) of one channel."""
    for name, expected in AIM_FINGERPRINTS[fixture].items():
        assert _fingerprint(*samples(name)) == expected, f"{fixture} {name}: differs from AiM"
    for name, digest in AIM_VALUE_SHA256[fixture].items():
        assert _values_sha256(samples(name)[1]) == digest, f"{fixture} {name}: values differ"
    if fixture == "issue68":
        for name, first in AIM_FIRST_SAMPLES_68.items():
            times, values = samples(name)
            assert list(zip(times[:2].tolist(), values[:2].tolist())) == first, name


def _spec_by_name(parsed):
    times, values = parsed.channel_timecodes(), parsed.channel_values()
    return lambda name: (times[_chs_index(parsed, name)], values[_chs_index(parsed, name)])


def _backend_by_name(log):
    def samples(name):
        table = log.channels[name]
        return table.column("timecodes").to_numpy(), table.column(name).to_numpy()

    return samples


def _check_spec_fields(parsed):
    for name, field in ACCEL_FIELDS.items():
        index = _chs_index(parsed, name)
        fields = {f for f, i in parsed.expansion_channel_map.items() if i == index}
        assert fields == {field}, f"{name}: resolved from {sorted(map(hex, fields))}"
        indices = {
            m.parsed["channel_index"]
            for m in parsed.data_messages()
            if m.msg_type == "c" and m.parsed["channel_field"] == field
        }
        assert indices == {index}, f"messages on {field:#x} resolve to {indices}, not {name}"


class TestAimExpansionStreams:
    """Every expansion stream equals AiM's, time and value, sample for sample.

    The spec is checked through its stock accessors (channel_timecodes(),
    channel_values()), the backends through their public tables; both take
    the session clock from the parse. The spec must also resolve the
    accelerometers' wire fields to the channels AiM names (#195).
    """

    def test_spec_issue68(self, issue68_parsed):
        assert issue68_parsed.time_offset() == SESSION_ORIGIN["issue68"]
        _check_spec_fields(issue68_parsed)
        _check_against_aim(_spec_by_name(issue68_parsed), "issue68")

    def test_spec_issue84(self, issue84_parsed):
        assert issue84_parsed.time_offset() == SESSION_ORIGIN["issue84"]
        _check_spec_fields(issue84_parsed)
        _check_against_aim(_spec_by_name(issue84_parsed), "issue84")

    def test_backend_issue68(self, issue68_backend):
        _check_against_aim(_backend_by_name(issue68_backend), "issue68")

    def test_backend_issue84(self, issue84_backend):
        _check_against_aim(_backend_by_name(issue84_backend), "issue84")


# ---------------------------------------------------------------------------
# Real fixtures: the AiM DLL itself, when Wine and the DLL are installed
# ---------------------------------------------------------------------------

# The IMU expansion device's channels: the seven V2/V3 streams, whose times
# and values must equal the DLL's exactly, and the three V1 rate gyros, whose
# values must.
EXPANSION_CHANNELS = tuple(AIM_FINGERPRINTS["issue68"])
GYRO_CHANNELS = ("RollRate", "PitchRate", "YawRate")
FIXTURE_PATHS = {"issue68": ISSUE68_XRZ, "issue84": ISSUE84_XRZ}


@functools.cache
def _dll_samples(fixture, name):
    """The DLL's (session ms, values) of one channel, one DLL run per channel.

    The 2026 DLL spells the shock pots "LR Shock Pot" and may append
    " (not logged)"; _dll_channel_samples accepts that alias.
    """
    dll = _dll_channel_samples(FIXTURE_PATHS[fixture], name)
    times = np.rint(np.asarray(dll["t_ms"], dtype="<f8")).astype("<i8")
    return times, np.asarray(dll["v"], dtype="<f8")


def _check_against_dll(samples, fixture):
    if not _dll_available():
        pytest.skip("AIM DLL or Wine not available")
    for name in EXPANSION_CHANNELS + GYRO_CHANNELS:
        dll_times, dll_values = _dll_samples(fixture, name)
        times, values = samples(name)
        values = np.asarray(values).astype("<f8")
        assert values.shape == dll_values.shape, f"{fixture} {name}: sample count"
        assert np.array_equal(values, dll_values), f"{fixture} {name}: values differ from the DLL"
        if name in EXPANSION_CHANNELS:
            assert (
                _fingerprint(dll_times, dll_values) == AIM_FINGERPRINTS[fixture][name]
            ), f"{fixture} {name}: the DLL differs from #196"
            assert np.array_equal(times, dll_times), f"{fixture} {name}: times differ from the DLL"


class TestAgainstDll:
    """Every sample of the IMU device's channels equals the DLL's.

    Times and values for the seven expansion streams, values for the V1
    gyros, with the session clock from the parse on both sides. The
    installed DLL must also reproduce the fingerprints recorded in #196.
    """

    def test_spec_issue68(self, issue68_parsed):
        _check_against_dll(_spec_by_name(issue68_parsed), "issue68")

    def test_spec_issue84(self, issue84_parsed):
        _check_against_dll(_spec_by_name(issue84_parsed), "issue84")

    def test_backend_issue68(self, issue68_backend):
        _check_against_dll(_backend_by_name(issue68_backend), "issue68")

    def test_backend_issue84(self, issue84_backend):
        _check_against_dll(_backend_by_name(issue84_backend), "issue84")


# ---------------------------------------------------------------------------
# Real fixtures: libxrk output preserved across #195 and #196 (not AiM)
# ---------------------------------------------------------------------------

# The V1 rate gyros as both backends returned them at 2c8ca66b1373, before
# #195: (rows, value SHA-256, timecode SHA-256). Values hashed as "<f8",
# timecodes as "<i8". These pin libxrk's own output, not AiM's: V2/V3
# decoding must not move a V1 channel of the same device.
PRESERVED = {
    "issue68": {
        "RollRate": (
            21736,
            "38430934979ad06e697297cda4a9106644041bf25787e6f0f20663737df27ed9",
            "19132418c7ac9143c4de82c6e1f26cffa6e4d74faf55920434eeda04ce749160",
        ),
        "PitchRate": (
            21736,
            "87b132b434ab2551a67a05a4a67f31230512e7ec53a86291c55bbfa3c628beb1",
            "19132418c7ac9143c4de82c6e1f26cffa6e4d74faf55920434eeda04ce749160",
        ),
        "YawRate": (
            21736,
            "1b9b2e6ac3287a42196ed5d0a7ad2540a6839dbb76f56e595d25e3497adbf972",
            "19132418c7ac9143c4de82c6e1f26cffa6e4d74faf55920434eeda04ce749160",
        ),
    },
    "issue84": {
        "RollRate": (
            12043,
            "49254d2e127228f81cdffed8fbd5fe6b1f2776d33c2035790687cd29249fac28",
            "677a61f76e02e060cf3735abbb364422dc82599468271274abd7460c3e58a610",
        ),
        "PitchRate": (
            12044,
            "42a87e77d877603807275425f8adf797b8533774869441185bef58383d2f3689",
            "503df0f5db5edf5d6dc12a54ec370234d4de4e141ddcee80aeb1a745ee3062bf",
        ),
        "YawRate": (
            12043,
            "251d967c2b78788b5801f29aee8293264da3517ea4636eefe2d230c480516b43",
            "bfed7ed8cb7adf980dafe1222437b36af1c5f390b23112c0f2357fea05811514",
        ),
    },
}


def _check_preserved(log, fixture):
    for name, (rows, values_digest, timecodes_digest) in PRESERVED[fixture].items():
        table = log.channels[name]
        assert table.num_rows == rows, name
        assert _values_sha256(table.column(name).to_numpy()) == values_digest, name
        timecodes = table.column("timecodes").to_numpy()
        assert _timecodes_sha256(timecodes) == timecodes_digest, name


class TestPreservedChannels:
    """The V1 rate gyros are unchanged."""

    def test_issue68(self, issue68_backend):
        _check_preserved(issue68_backend, "issue68")

    def test_issue84(self, issue84_backend):
        _check_preserved(issue84_backend, "issue84")
