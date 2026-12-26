"""V2/V3 (c channel_field -> channel resolution (issue #195).

A V2/V3 expansion message's 16-bit channel_field encodes the CHS index of the
channel it carries, as `(channel_field & 0x0FFF) >> 3`, and resolves whenever
that CHS exists (`spec.xrk_format.expansion_channel_index`); its payload holds
samples of that channel's own size and encoding
(`spec.xrk_format.expansion_samples`). The readers used to assign the
fields to channels by position instead (fields sorted against CHS channels
sorted by hardware_ref and source_channel_id), which swapped LateralAcc and
InlineAcc on the issue68 and issue84 loggers, whose source IDs run 21, 20, 22
in CHS order.

Three kinds of check, kept apart on purpose:

* Synthetic streams (`synthetic_cases.expansion_reordered_ids`,
  `expansion_missing_chs`, `expansion_sample_sizes`) with hand-written
  expected channels, values and timecodes, run through the spec and both
  compiled backends, and the sample-size stream through the AiM DLL.
* AiM expectations on the real fixtures: SHA-256 of each horizontal axis's
  complete ordered values and the first values on #68, from AiM's
  MatLabXRK DLL (issue #195). These are independent of every libxrk reader,
  so they fail even if the spec, Cython and Rust share a resolution mistake.
* Pins of libxrk's own output that the fix must not change (the vertical
  axis, the shock pots and the V1 rate gyros) and of the horizontal axes'
  timecodes. These are NOT AiM expectations.
"""

import functools
import hashlib

import numpy as np
import pytest

from spec.tests.conftest import (
    ISSUE68_XRZ,
    ISSUE84_XRZ,
    _dll_available,
    _dll_channel_samples,
    cython_aim_xrk,
    rust_aim_xrk,
)
from spec.tests.synthetic_cases import (
    SAMPLE_SIZE_ORPHANS,
    expansion_cases,
    expansion_missing_chs,
    expansion_reordered_ids,
    expansion_sample_sizes,
    src_controls,
)
from spec.tests.test_spec import _decode_c_variant_samples
from spec.xrk_format import parse_xrk_bytes


def _values_sha256(values):
    """SHA-256 of the ordered values widened to little-endian float64 (issue #195)."""
    return hashlib.sha256(np.asarray(values, dtype="<f8").tobytes()).hexdigest()


def _timecodes_sha256(timecodes):
    return hashlib.sha256(np.asarray(timecodes, dtype="<i8").tobytes()).hexdigest()


def _chs_index(parsed, name):
    (index,) = [i for i, ch in parsed.channels.items() if ch.name == name]
    return index


def _spec_ordered_values(parsed, index):
    """The spec's samples for an expansion channel, in time order.

    The spec resolves each message's channel but does not place its samples
    (#151): `_decode_c_variant_samples` is the test-side placement rule that
    TestIssue68SpecVsBackends checks against both backends.
    """
    samples = _decode_c_variant_samples(parsed, index)
    return [samples[t] for t in sorted(samples)]


# ---------------------------------------------------------------------------
# Synthetic streams
# ---------------------------------------------------------------------------

# Expected output, written from the streams' construction in synthetic_cases,
# not from any reader: {name: (field -> channel map entries, [(session ms, value)])}.
# The session clock starts at the (S sample at 500 ms.
SYNTHETIC = {
    "reordered-ids": (
        expansion_reordered_ids,
        {0x1010: 2, 0x1014: 2, 0x1018: 3, 0x101C: 3, 0x102C: 5, 0x1034: 6, 0x103C: 7},
        {
            "Pot A": [(496, 11), (498, 12), (500, 10), (502, 14), (504, 13)],
            "Pot B": [(496, 21), (500, 20), (502, 23), (504, 22)],
            "Lateral": [(496, 0.5), (498, 0.25), (506, 1.0), (508, 0.75)],
            "Inline": [(516, -3), (518, -2)],
            "Vertical": [(526, -1.25), (528, -1)],
        },
    ),
    "missing-chs": (
        expansion_missing_chs,
        {0x1018: 3, 0x101C: 3, 0x102C: 5, 0x103C: 7, 0x1044: 8},
        {
            "Pot B": [(496, 21), (500, 20), (502, 23), (504, 22)],
            "Lateral": [(496, 0.5), (498, 0.25), (506, 1.0), (508, 0.75)],
            "Vertical": [(526, -1.25), (528, -1)],
            # An int16 channel: the payload's float16 7.0 and 8.0 read as
            # int16. AiM's 2026 DLL (MatLabXRK-2022-64-ReleaseU.dll, Nov 2026)
            # returns 18432 then 18176 for this layout; the timecodes are
            # libxrk's usual +4-side orphan placement (tc - 4, tc - 2).
            "Counter": [(536, 18432), (538, 18176)],
        },
    ),
    # Values of the orphan channels, in order, are AiM's 2026 DLL's on this
    # layout (issue #195), int32 exact where the DLL rounds it to float32; so
    # are the first six P8 values (2, 3, 4, 5, 6, 1) and the first five P16
    # values. Every timecode, and the rest of the pair values, are written
    # from the slot table (spec.xrk_format.expansion_sample_slots).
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
            # +4-side V2 with n samples: s1 .. s(n-1), s0 at tc-4, tc-2, ...
            "O8": [(996, 18), (998, 19), (1000, 20), (1002, 17)]
            + [(1036, 34), (1038, 35), (1040, 36), (1042, 33)],
            "O16": [(1096, 5139), (1098, 4625), (1136, 9251), (1138, 8737)],
            "OU16": [(1196, 5139), (1198, 4625), (1236, 9251), (1238, 8737)],
            "O32": [(1296, 336794129), (1336, 606282273)],
            "OF32": [(1396, 7.425166366716395e-27), (1436, 3.537389913107495e-17)],
            "OF16": [
                (1496, 0.0009946823120117188),
                (1498, 0.0007405281066894531),
                (1536, 0.0161590576171875),
                (1538, 0.01197052001953125),
            ],
            # uint8 pair (n = 4, m = 2), from 1000: base V2 s1 s2 s3 at
            # 996..1000 and s0 at 1006; V3 at 1002, 1004 (beats the +4 V2's
            # priority 1 there); +4 V2 s0 7 at 1008, overwritten by the second
            # base V2's s2 15 (priority 3); its s1 14 loses 1006 to the first
            # base V2's s0 1 (equal priority, earlier message); V3 after the
            # +4 V2 at 1012, 1014; second base V2 s3 16 at 1010, s0 13 at 1016.
            "P8": [
                (496, 2),
                (498, 3),
                (500, 4),
                (502, 5),
                (504, 6),
                (506, 1),
                (508, 15),
                (510, 16),
                (512, 11),
                (514, 12),
                (516, 13),
            ],
            # int16 pair (n = 2, m = 1): the 2-byte placement.
            "P16": [
                (596, 1027),
                (598, 1541),
                (600, 513),
                (602, 2569),
                (604, 2055),
                (606, 4111),
                (608, 3083),
                (610, 3597),
            ],
            # int32 pair (n = 1, m = 0): one sample per V2 at tc-4; the V3s
            # carry none.
            "P32": [(696, 67305985), (702, 168364039), (706, 269422093)],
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

    def test_spec_values(self, case):
        """The spec's resolved messages give each channel its own values, in order."""
        build, _, expected = SYNTHETIC[case]
        parsed = parse_xrk_bytes(build())
        for name, samples in expected.items():
            values = _spec_ordered_values(parsed, _chs_index(parsed, name))
            assert values == [v for _, v in samples], name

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


def _dll_samples_by_name(path, name):
    """The DLL's samples of one channel; it may list it as "<name> (not logged)"."""
    for candidate in (name, name + " (not logged)"):
        try:
            return _dll_channel_samples(path, candidate)
        except RuntimeError:
            continue
    raise AssertionError(f"the DLL has no channel {name!r}")


class TestSampleSizesAgainstDll:
    """Orphan V2s on 1-, 2- and 4-byte channels: values in order equal the DLL's.

    Values only: the DLL spaces the samples by the channel period, libxrk
    by its slot table (#196). The DLL returns int32 samples rounded to
    float32, so O32 is compared after rounding both sides to float32.

    The DLL reads the stream with AiM's SRC frame inserted
    (`synthetic_cases.src_controls`), the readers the plain stream: the
    2026 DLL rejects the standalone stream, and the 2018 DLL returns the
    same values for both.
    """

    @pytest.mark.parametrize("backend_name", BACKENDS)
    def test_orphan_values(self, backend_name, tmp_path):
        if not _dll_available():
            pytest.skip("AIM DLL or Wine not available")
        raw = expansion_sample_sizes()
        path = tmp_path / "sample-sizes.xrk"
        path.write_bytes(src_controls()["expansion-sample-sizes.xrk"])
        log = BACKENDS[backend_name](raw)
        for _, name, _, _ in SAMPLE_SIZE_ORPHANS:
            dll = np.asarray(_dll_samples_by_name(path, name)["v"], dtype="<f8")
            ours = log.channels[name].column(name).to_numpy().astype("<f8")
            if name == "O32":
                dll, ours = dll.astype("<f4"), ours.astype("<f4")
            assert ours.shape == dll.shape, f"{name}: sample count"
            assert np.array_equal(ours, dll), f"{name}: {ours.tolist()} != DLL {dll.tolist()}"


class TestAuditExpansionCase:
    """`expansion.xrk`, the DLL audit's V2/V3 input, still reaches its channels.

    Its fields used to be arbitrary (0x100, 0x104, 0x101), which the positional
    rule accepted. Under the encoded-index rule they named a CHS index the
    stream does not have, so every V2/V3 sample was dropped and the case
    checked nothing. The fields now encode the Pot and Accel indices; the
    expected samples are written from the stream (V3 before any anchor
    dropped, V3 after a base and after a +4 anchor, an 11 ms cycle), with the
    session clock starting at the earliest sample, 996 ms.
    """

    EXPECTED = {
        "Pot": [(0, 2), (2, 3), (4, 1), (7, 5), (9, 4), (11, 10), (13, 6), (15, 9)],
        "Accel": [(10, 8), (12, 7)],
        "Legacy": [(15, 11)],
    }

    def test_spec_channel_map(self):
        parsed = parse_xrk_bytes(expansion_cases())
        assert parsed.expansion_channel_map == {0x1000: 0, 0x1004: 0, 0x100C: 1}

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

# SHA-256 of the complete ordered values, widened to "<f8", in AiM DLL order
# (MatLabXRK-2022-64-ReleaseU.dll built Nov 25 2026; the 2018 DLL agrees).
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
# The first two values AiM returns on #68.
AIM_FIRST_VALUES_68 = {
    "LateralAcc": [0.1553955078125, 0.16015625],
    "InlineAcc": [0.47705078125, 0.485595703125],
    "VerticalAc": [-1.02734375, -1.029296875],
}
# The wire field that carries each accelerometer on both loggers. This table
# states the observed fact the AiM hashes confirm (0x12ac's values are
# LateralAcc's in AiM); it is written out, not computed from the spec's rule.
ACCEL_FIELDS = {"LateralAcc": 0x12AC, "InlineAcc": 0x12B4, "VerticalAc": 0x12BC}


def _check_spec_against_aim(parsed, fixture):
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
    for name, digest in AIM_VALUE_SHA256[fixture].items():
        values = _spec_ordered_values(parsed, _chs_index(parsed, name))
        assert _values_sha256(values) == digest, f"{fixture} {name}: values differ from AiM"
    if fixture == "issue68":
        for name, first in AIM_FIRST_VALUES_68.items():
            assert _spec_ordered_values(parsed, _chs_index(parsed, name))[:2] == first, name


def _check_backend_against_aim(log, fixture):
    for name, digest in AIM_VALUE_SHA256[fixture].items():
        values = log.channels[name].column(name).to_numpy()
        assert _values_sha256(values) == digest, f"{fixture} {name}: values differ from AiM"
    if fixture == "issue68":
        for name, first in AIM_FIRST_VALUES_68.items():
            assert log.channels[name].column(name).slice(0, 2).to_pylist() == first, name


class TestAimAccelerometers:
    """The horizontal axes under their public names match AiM, value for value.

    The spec's stock sample accessor (`channel_values()`) leaves V2/V3 out
    at this revision (#151), so the spec is checked on its resolved messages:
    the messages on 0x12ac must resolve to the CHS channel named LateralAcc,
    and their float16 payloads, in time order, must hash to AiM's LateralAcc.
    """

    def test_spec_issue68(self, issue68_parsed):
        _check_spec_against_aim(issue68_parsed, "issue68")

    def test_spec_issue84(self, issue84_parsed):
        _check_spec_against_aim(issue84_parsed, "issue84")

    def test_backend_issue68(self, issue68_backend):
        _check_backend_against_aim(issue68_backend, "issue68")

    def test_backend_issue84(self, issue84_backend):
        _check_backend_against_aim(issue84_backend, "issue84")


# ---------------------------------------------------------------------------
# Real fixtures: the AiM DLL itself, when Wine and the DLL are installed
# ---------------------------------------------------------------------------

# Channels of the IMU expansion device whose complete ordered values the DLL
# and both backends agree on exactly: the three V2 accelerometers and the
# three V1 rate gyros. The shock pots are left out: libxrk returns a few more
# samples than the DLL there (#196), which #195 did not change.
DLL_EXACT_CHANNELS = ("LateralAcc", "InlineAcc", "VerticalAc", "RollRate", "PitchRate", "YawRate")
FIXTURE_PATHS = {"issue68": ISSUE68_XRZ, "issue84": ISSUE84_XRZ}


@functools.cache
def _dll_values(fixture):
    """{name: the DLL's ordered values} for DLL_EXACT_CHANNELS, one DLL run per channel."""
    path = FIXTURE_PATHS[fixture]
    return {name: _dll_channel_samples(path, name)["v"] for name in DLL_EXACT_CHANNELS}


def _check_backend_against_dll(log, fixture):
    if not _dll_available():
        pytest.skip("AIM DLL or Wine not available")
    dll = _dll_values(fixture)
    for name, digest in AIM_VALUE_SHA256[fixture].items():
        assert _values_sha256(dll[name]) == digest, f"{fixture} {name}: DLL differs from #195"
    for name in DLL_EXACT_CHANNELS:
        values = log.channels[name].column(name).to_numpy().astype("<f8")
        expected = np.asarray(dll[name], dtype="<f8")
        assert values.shape == expected.shape, f"{fixture} {name}: sample count"
        assert np.array_equal(values, expected), f"{fixture} {name}: values differ from the DLL"


class TestAgainstDll:
    """Every ordered value of the IMU channels equals the DLL's, under each name.

    Values only. Timing is a separate matter: the DLL spaces the V2
    accelerometers evenly, which libxrk's V2 sample placement does not (#196).
    The installed DLL must also reproduce the hashes recorded in #195.
    """

    def test_issue68(self, issue68_backend):
        _check_backend_against_dll(issue68_backend, "issue68")

    def test_issue84(self, issue84_backend):
        _check_backend_against_dll(issue84_backend, "issue84")


# ---------------------------------------------------------------------------
# Real fixtures: libxrk output preserved across the #195 fix (not AiM)
# ---------------------------------------------------------------------------

# libxrk output preserved across the #195 fix: (rows, value SHA-256,
# timecode SHA-256) of each channel as both backends returned it at
# 2c8ca66b1373, before the fix. Values hashed as "<f8", timecodes as "<i8".
# These pin libxrk's own output, not AiM's: only the horizontal axes moved.
PRESERVED = {
    "issue68": {
        "VerticalAc": (
            43472,
            "d76da92704538d328e98ab6bfdba5e648c6ed381f829633ad3ca1e6232362332",
            "9d785f27a50e3f2abfb3e31f236d5c58aafc81e28deaaf899f535a00c59d3b41",
        ),
        "LR_Shock_Pot": (
            213406,
            "70de57488709cd40c5446021a70c1679d6972555a0b398699a152fdc08cb977f",
            "f179d5be69835cf3a8bfd26b74c33f78879f4b3f84d008c383eb044f148b5572",
        ),
        "RR_Shock_Pot": (
            213406,
            "478b6a9bf3b01f471176a163aed379a93d5fec343e22c0122b31c5f1e85be1f5",
            "f179d5be69835cf3a8bfd26b74c33f78879f4b3f84d008c383eb044f148b5572",
        ),
        "LF_Shock_Pot": (
            213422,
            "d288dd96b12c80b026eadba4aeed50167eced7e46f5c45b858fe821893d37d3d",
            "97c083cb05b218ed9de9974bc7502808a3e589bd3a4c4837ef6e60247961219a",
        ),
        "RF_Shock_Pot": (
            213422,
            "7f8cb8020eaa4e597ddb70f745140f9d73247daf4130577ff1872fea8ab75f68",
            "97c083cb05b218ed9de9974bc7502808a3e589bd3a4c4837ef6e60247961219a",
        ),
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
        "VerticalAc": (
            24084,
            "305bb00df6580f1b29e721ec33679a4581dffc71fd184525ef3be514b0f8124d",
            "b541ec5702e640d4ae555fde097ce342ec0dde864a9c34f2935d780f3196789d",
        ),
        "LR_Shock_Pot": (
            118199,
            "4f6579db92e80a7f0a6fbc2cd489578e66ae9fef295744dda4b13035a882c8e3",
            "3eb9a0f9771df1781ca690c217d8cd7e266ad819a118253266981ae638a3143d",
        ),
        "RR_Shock_Pot": (
            118199,
            "8bea9f637d0965887383621443a23b78bfa4b587aa42d9e7495f62f4e09c869b",
            "3eb9a0f9771df1781ca690c217d8cd7e266ad819a118253266981ae638a3143d",
        ),
        "LF_Shock_Pot": (
            118174,
            "25f0487d72aaac92f85b5346abe111f86fdf6d7354822de17354015d38b12872",
            "a4889a4a94421901826649b3194a722e0c239a1c414b6b1dc550dc13e4756035",
        ),
        "RF_Shock_Pot": (
            118172,
            "6a08f336a42c86f299db9ac13eb3dd0c6b6705cf532f5418554135ef2d25bae6",
            "cc693505d3c1ff1fb555031a168f37af27c5a0ad308a9e26d78b35fb51b0c629",
        ),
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
    """VerticalAc, the four shock pots and the V1 rate gyros are unchanged."""

    def test_issue68(self, issue68_backend):
        _check_preserved(issue68_backend, "issue68")

    def test_issue84(self, issue84_backend):
        _check_preserved(issue84_backend, "issue84")


# ---------------------------------------------------------------------------
# Real fixtures: horizontal-axis timing, checked apart from values
# ---------------------------------------------------------------------------

# libxrk output before the #195 fix (not AiM; there is no AiM timing
# expectation here): SHA-256 of the "<i8" timecodes each backend returned
# under each name at 2c8ca66b1373.
PRE_FIX_TIMECODES_SHA256 = {
    "issue68": {
        "LateralAcc": "9d785f27a50e3f2abfb3e31f236d5c58aafc81e28deaaf899f535a00c59d3b41",
        "InlineAcc": "9d785f27a50e3f2abfb3e31f236d5c58aafc81e28deaaf899f535a00c59d3b41",
    },
    "issue84": {
        "LateralAcc": "f9a0f3bfee27f048f1dd48c455135e26b3ad5335bf4d4d77c6d5600f7a5696e7",
        "InlineAcc": "f9a0f3bfee27f048f1dd48c455135e26b3ad5335bf4d4d77c6d5600f7a5696e7",
    },
}


def _check_timing_follows_field(log, fixture):
    before = PRE_FIX_TIMECODES_SHA256[fixture]
    for name, was in (("LateralAcc", "InlineAcc"), ("InlineAcc", "LateralAcc")):
        timecodes = log.channels[name].column("timecodes").to_numpy()
        assert _timecodes_sha256(timecodes) == before[was], f"{fixture} {name}"


class TestHorizontalTiming:
    """Each horizontal axis's timecodes travel with its wire field.

    The fix moves 0x12ac's samples from InlineAcc to LateralAcc and 0x12b4's
    the other way, so the timecodes that were under InlineAcc before the fix
    are under LateralAcc after it, and vice versa.

    On both fixtures the two fields happen to carry identical timecode
    arrays, so this check cannot tell a swap from no swap there; it guards
    against the fix disturbing their timing. The synthetic reordered-ids
    case, whose horizontal fields have different timecodes and counts, is
    the discriminating check (TestSyntheticResolution).
    """

    def test_issue68(self, issue68_backend):
        _check_timing_follows_field(issue68_backend, "issue68")

    def test_issue84(self, issue84_backend):
        _check_timing_follows_field(issue84_backend, "issue84")
