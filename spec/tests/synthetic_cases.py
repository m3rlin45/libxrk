"""Deterministic XRK/XRZ inputs with independently authored logger values.

Run ``uv run python -m spec.tests.synthetic_cases OUT_DIR`` to make the files
and print a JSON-lines manifest for the same inputs used by the tests. Add
``--src-controls`` to emit only paired controls containing the official SRC frame.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import struct
import zlib
from pathlib import Path

from tests import gps_synth, xrk_patch

OFFICIAL = Path(__file__).resolve().parents[2] / "tests/test_data/aim_official/test.xrk"
INT32_DECODERS = (0, 3, 8, 12, 22, 24, 26, 27, 31, 32, 33, 37, 38, 39)


def header(token: bytes, payload: bytes, version: int = 1) -> bytes:
    token = token.ljust(4, b"\0")
    return (
        b"<h"
        + struct.pack("<4siB", token, len(payload), version)
        + b">"
        + payload
        + b"<"
        + struct.pack("<4sH", token, sum(payload) & 0xFFFF)
        + b">"
    )


def channel(
    index: int,
    name: str,
    decoder: int,
    width: int,
    *,
    unit: int = 0,
    period_us: int = 10_000,
    short_name: bytes = b"Test",
    hardware_id: int = 0,
    hardware_ref: int = 0,
    source_id: int | None = None,
) -> bytes:
    payload = bytearray(112)
    source = index if source_id is None else source_id
    struct.pack_into("<H2xHHI", payload, 0, index, hardware_id, source, hardware_ref)
    payload[12] = unit
    payload[16] = 1  # internal source type
    payload[20] = decoder
    struct.pack_into("<8s24s", payload, 24, short_name, name.encode("ascii"))
    struct.pack_into("<IHHB", payload, 64, period_us, 0, 0, width)
    payload[84] = 1
    struct.pack_into("<I", payload, 88, index)
    payload[92] = width
    struct.pack_into("<4f", payload, 96, -0.0, 0.125, -1.25, 123.456)
    return header(b"CHS", payload)


def config(*definitions: bytes) -> bytes:
    return header(b"CNF", b"".join(definitions))


def sample(time: int, index: int, data: bytes) -> bytes:
    return b"(S" + struct.pack("<iH", time, index) + data + b")"


def burst(time: int, index: int, samples: tuple[bytes, ...]) -> bytes:
    return b"(M" + struct.pack("<iHH", time, index, len(samples)) + b"".join(samples) + b")"


def group(index: int, *members: int) -> bytes:
    return header(b"GRP", struct.pack(f"<{len(members) + 2}H", index, len(members), *members))


def group_sample(time: int, index: int, data: bytes) -> bytes:
    return b"(G" + struct.pack("<iH", time, index) + data + b")"


def lap(num: int, duration: int, end: int, *, version: int = 1, segment: int = 0) -> bytes:
    payload = bytes([0, segment]) + struct.pack("<HI8xI", num, duration, end)
    if version == 2:
        # The legacy offset deliberately encodes a different value.
        payload = payload[:16] + struct.pack("<I8xI", duration - 3, end)
    return header(b"LAP", payload, version)


def expansion(field: int, variant: int, t: int, *values: float) -> bytes:
    material = struct.pack(f"<{len(values)}e", *values)
    if variant == 3:
        return b"(c\x01" + struct.pack("<H", field) + b"\x84\x02" + material + b")"
    subtype = 6 if variant == 1 else 8
    return b"(c\x00" + struct.pack("<HBBi", field, 0x84, subtype, t) + material + b")"


def decoder_inputs(unit: int) -> bytes:
    i32 = [struct.pack("<i", x) for x in (-(2**31), -(2**24 + 1), -1, 0, 2**24 + 1, 2**31 - 1)]
    i16 = [struct.pack("<h", x) for x in (-32768, -1001, -1, 0, 1001, 32767)]
    u16 = [struct.pack("<H", x) for x in (0, 1, 127, 255, 32768, 65535)]
    gear = [struct.pack("<H", x) for x in (0, 48, 49, 54, 55, 78, 82, 256, 65535)]
    f16 = [struct.pack("<H", x) for x in (0, 0x8000, 1, 0x8001, 0x7BFF, 0x7C00, 0xFC00, 0xFD01)]
    f32 = [
        struct.pack("<I", x)
        for x in (
            0,
            0x80000000,
            1,
            0x80000001,
            0x7F7FFFFF,
            0x7F800000,
            0xFF800000,
            0xFF800001,
        )
    ]
    vectors = [(d, i32) for d in INT32_DECODERS]
    vectors += [(1, u16), (4, i16), (6, f32), (11, i16), (13, [b"\0", b"\x80", b"\xff"])]
    vectors += [(15, gear), (20, f16)]
    definitions, samples = [], []
    for index, (decoder, values) in enumerate(vectors):
        # Nonzero padding catches accidental full-slot decoding.
        padding = b"\xa5\x5a" if index % 2 else b""
        definitions.append(
            channel(index, f"Decoder {decoder}", decoder, len(values[0]) + len(padding), unit=unit)
        )
        samples.extend(sample(1000 + i * 10, index, raw + padding) for i, raw in enumerate(values))
    return config(*definitions) + b"".join(samples)


def fp16_inputs() -> bytes:
    # Both channels get every sign/exponent/mantissa, including all NaN encodings.
    definitions = config(channel(0, "Half bits", 20, 2), channel(1, "Half mV", 20, 2, unit=149))
    return definitions + b"".join(
        sample(10 * i, index, struct.pack("<H", i)) for i in range(65536) for index in (0, 1)
    )


def manual_gear() -> bytes:
    definitions = config(
        channel(0, "Calculated_Gear", 6, 8, unit=149),
        channel(1, "PreCalcGear", 20, 8, unit=149),
    )
    # The manual gear bits select 3/7/0 regardless of the CHS decoder.
    gears = (0x3F830000, 0x40070000, 0x400B0000)
    return definitions + b"".join(
        sample(1000 + 10 * i, index, struct.pack("<Q", raw))
        for i, raw in enumerate(gears)
        for index in (0, 1)
    )


def mixed_streams() -> bytes:
    def signed(*values: int) -> tuple[bytes, ...]:
        return tuple(struct.pack("<h", value) for value in values)

    return b"".join(
        (
            config(channel(0, "Mixed", 4, 2), channel(1, "Group only", 13, 1), group(1, 1, 99, 0)),
            sample(1020, 0, signed(11)[0]),
            group_sample(1000, 1, b"\x15" + signed(21)[0]),
            burst(1010, 0, signed(31, 32, 33)),
            burst(1030, 0, signed(91, 34, 35)),  # overlapping first sample
            sample(1020, 0, signed(92)[0]),  # duplicate S, different value
            sample(1019, 0, signed(93)[0]),  # backwards S, same source
            expansion(4, 1, 1040, 1.0),  # float bit pattern through the i16 codec
            group_sample(1000, 1, b"\x63" + signed(94)[0]),  # duplicate G
            group_sample(1050, 1, b"\x16" + signed(22)[0]),
            sample(1060, 0, signed(12)[0]),
        )
    )


def restart() -> bytes:
    return b"".join(
        (
            config(channel(0, "Before", 4, 2)),
            sample(1100, 0, struct.pack("<h", 1)),
            sample(1110, 0, struct.pack("<h", 2)),
            config(channel(0, "After", 4, 2)),
            sample(1090, 0, struct.pack("<h", 3)),
            sample(1100, 0, struct.pack("<h", 4)),
        )
    )


def separate_streams() -> bytes:
    return b"".join(
        (
            config(
                channel(0, "Single", 4, 2),
                channel(1, "Grouped", 13, 1),
                channel(2, "Multi", 4, 2, period_us=10_500),
                group(1, 99, 1),
            ),
            sample(1020, 0, struct.pack("<h", -1)),
            group_sample(1000, 1, b"\x15"),
            burst(1010, 2, (b"\x1f\0", b"\x20\0", b"\x21\0")),
            burst(1030, 2, (b"\x63\0", b"\x22\0", b"\x23\0")),
            sample(1020, 0, struct.pack("<h", -99)),
            sample(1040, 0, struct.pack("<h", -2)),
            group_sample(1040, 1, b"\x16"),
        )
    )


def name_collision() -> bytes:
    return (
        config(
            channel(0, "Empty first", 4, 2),
            channel(1, "Sensor", 4, 2),
            channel(2, "Sensor", 4, 2),
            channel(3, "Sensor dup 2", 4, 2),
            channel(4, "Empty first", 4, 2),
        )
        + sample(1000, 1, b"\x01\0")
        + sample(1000, 2, b"\x02\0")
        + sample(1000, 3, b"\x03\0")
        + sample(1000, 4, b"\x04\0")
    )


def expansion_cases() -> bytes:
    """V2/V3 anchoring and placement on one pair (Pot) and one orphan (Accel).

    A V2/V3 channel_field encodes its CHS index as (field & 0x0FFF) >> 3
    (issue #195): 0x1000/0x1004 -> 0 Pot, 0x100C -> 1 Accel.
    """
    return b"".join(
        (
            config(
                channel(0, "Pot", 20, 2, period_us=2000, hardware_id=1, hardware_ref=2),
                channel(1, "Accel", 20, 2, hardware_id=1, hardware_ref=2),
                channel(2, "Legacy", 20, 2),
            ),
            expansion(0x1004, 3, 0, 99),  # V3 before its first anchor
            expansion(0x1000, 2, 1000, 1, 2),
            expansion(0x1004, 3, 0, 3),  # prior base anchor
            expansion(0x1004, 2, 1007, 4, 5),
            expansion(0x1004, 3, 0, 6),  # prior plus4 anchor
            expansion(0x100C, 2, 1010, 7, 8),  # orphan V2 accelerometer
            expansion(0x1000, 2, 1011, 9, 10),  # 11ms cycle
            expansion(20, 1, 1011, 11),
        )
    )


def _expansion_device(*definitions: bytes) -> bytes:
    """A configuration with one non-expansion channel and its first sample.

    The (S sample at 500 ms is the earliest timecode in the stream, so every
    reader's session clock starts there whatever happens to the (c fields.
    """
    return config(channel(0, "Clock", 4, 2), *definitions) + sample(500, 0, b"\x01\x00")


def _pot(index: int, name: str, source_id: int) -> bytes:
    period = 2000  # 500 Hz, the shock-pot rate
    return channel(
        index, name, 20, 2, period_us=period, hardware_id=1, hardware_ref=7, source_id=source_id
    )


def _accel(index: int, name: str, source_id: int, decoder: int = 20) -> bytes:
    return channel(index, name, decoder, 2, hardware_id=1, hardware_ref=9, source_id=source_id)


def expansion_reordered_ids() -> bytes:
    """Two expansion devices whose source channel IDs run against CHS order.

    A V2/V3 channel_field encodes its CHS index as (field & 0x0FFF) >> 3
    (issue #195): 0x1010/0x1014 -> 2, 0x1018/0x101C -> 3, 0x102C -> 5,
    0x1034 -> 6, 0x103C -> 7. Both pots share hardware_ref 7 and the three
    accelerometers hardware_ref 9, and on each device the first two channels
    have their source IDs reversed (as LateralAcc 21 / InlineAcc 20 on the
    issue68 logger), so sorting by (hardware_ref, source ID) swaps them.
    """
    return b"".join(
        (
            _expansion_device(
                _pot(2, "Pot A", 31),
                _pot(3, "Pot B", 30),
                _accel(5, "Lateral", 21),
                _accel(6, "Inline", 20),
                _accel(7, "Vertical", 22),
            ),
            expansion(0x1010, 2, 1000, 10, 11),  # Pot A base: 10 @1000, 11 @996
            expansion(0x1018, 2, 1000, 20, 21),  # Pot B base: 20 @1000, 21 @996
            expansion(0x102C, 2, 1000, 0.25, 0.5),  # Lateral: 0.25 @998, 0.5 @996
            expansion(0x1014, 3, 0, 12),  # Pot A V3 after its base: 12 @998
            expansion(0x1014, 2, 1006, 13, 14),  # Pot A +4: 13 @1004, 14 @1002
            expansion(0x101C, 2, 1006, 22, 23),  # Pot B +4: 22 @1004, 23 @1002
            expansion(0x102C, 2, 1010, 0.75, 1.0),  # Lateral: 0.75 @1008, 1.0 @1006
            expansion(0x1034, 2, 1020, -2, -3),  # Inline: -2 @1018, -3 @1016
            expansion(0x103C, 2, 1030, -1, -1.25),  # Vertical: -1 @1028, -1.25 @1026
        )
    )


def expansion_missing_chs() -> bytes:
    """channel_fields whose encoded index has no CHS.

    0x1010/0x1014 (index 2) and 0x1034 (index 6) have no CHS. Their samples
    are dropped, and the fields beside them (Pot B, Lateral, Vertical,
    Counter) keep their own channels instead of moving up into the gaps.
    0x1044 (index 8) is an int16 channel, whose payload is read as int16.
    """
    return b"".join(
        (
            _expansion_device(
                _pot(3, "Pot B", 30),
                _accel(5, "Lateral", 21),
                _accel(7, "Vertical", 22),
                _accel(8, "Counter", 23, decoder=4),
            ),
            expansion(0x1010, 2, 1000, 90, 91),  # index 2: no CHS
            expansion(0x1018, 2, 1000, 20, 21),
            expansion(0x102C, 2, 1000, 0.25, 0.5),
            expansion(0x1014, 3, 0, 92),  # index 2: no CHS
            expansion(0x1014, 2, 1006, 93, 94),  # index 2: no CHS
            expansion(0x101C, 2, 1006, 22, 23),
            expansion(0x102C, 2, 1010, 0.75, 1.0),
            expansion(0x1034, 2, 1020, -2, -3),  # index 6: no CHS
            expansion(0x103C, 2, 1030, -1, -1.25),
            expansion(0x1044, 2, 1040, 7, 8),  # index 8: int16 CHS, 18176 @1038, 18432 @1036
        )
    )


def _raw_v2(field: int, t: int, payload: bytes) -> bytes:
    return b"(c\x00" + struct.pack("<HBBi", field, 0x84, 8, t) + payload + b")"


def _raw_v3(field: int, payload: bytes) -> bytes:
    return b"(c\x01" + struct.pack("<H", field) + b"\x84\x02" + payload + b")"


# Orphan channels of expansion_sample_sizes: (index, name, decoder, sample size).
SAMPLE_SIZE_ORPHANS = (
    (2, "O8", 13, 1),  # uint8
    (3, "O16", 4, 2),  # int16
    (4, "OU16", 1, 2),  # uint16
    (5, "O32", 0, 4),  # int32
    (6, "OF32", 6, 4),  # float32
    (7, "OF16", 20, 2),  # float16
)
# Paired channels: (index, name, decoder, sample size).
SAMPLE_SIZE_PAIRS = (
    (8, "P8", 13, 1),  # uint8
    (9, "P16", 4, 2),  # int16
    (10, "P32", 0, 4),  # int32: a group with a V3 (6 bytes) has no sample
)


def expansion_sample_sizes() -> bytes:
    """V2/V3 messages on channels whose samples are 1, 2 or 4 bytes.

    A V2/V3 sample group holds samples of its channel's own size, decoded
    with the channel's decoder (spec.xrk_format.expansion_group_samples). Each orphan
    channel (10 ms, +4-side field) gets two V2s, payloads 11 12 13 14 and
    21 22 23 24 (hex), 40 ms apart from 1500 + 100 * k. Each pair (2 ms)
    gets, from 1000 + 100 * k: V2 base 01 02 03 04, V3 05 06, V2 +4 at +6 ms
    07 08 09 0a, V3 0b 0c, V2 base at +10 ms 0d 0e 0f 10. These are the
    layouts run through AiM's 2026 DLL for issue #195, and through both
    DLL builds for #196.
    """
    msgs = []
    for k, (index, _, _, _) in enumerate(SAMPLE_SIZE_PAIRS):
        base, t = 0x1000 | (index << 3), 1000 + 100 * k
        msgs += [
            _raw_v2(base, t, bytes([1, 2, 3, 4])),
            _raw_v3(base | 4, bytes([5, 6])),
            _raw_v2(base | 4, t + 6, bytes([7, 8, 9, 10])),
            _raw_v3(base | 4, bytes([11, 12])),
            _raw_v2(base, t + 10, bytes([13, 14, 15, 16])),
        ]
    for k, (index, _, _, _) in enumerate(SAMPLE_SIZE_ORPHANS):
        field, t = 0x1004 | (index << 3), 1500 + 100 * k
        msgs += [
            _raw_v2(field, t, bytes([0x11, 0x12, 0x13, 0x14])),
            _raw_v2(field, t + 40, bytes([0x21, 0x22, 0x23, 0x24])),
        ]
    definitions = [
        channel(i, name, decoder, width, hardware_id=1, hardware_ref=9)
        for i, name, decoder, width in SAMPLE_SIZE_ORPHANS
    ] + [
        channel(i, name, decoder, width, period_us=2000, hardware_id=1, hardware_ref=7)
        for i, name, decoder, width in SAMPLE_SIZE_PAIRS
    ]
    return _expansion_device(*definitions) + b"".join(msgs)


def _raw_v1(field: int, t: int, payload: bytes) -> bytes:
    return b"(c\x00" + struct.pack("<HBBi", field, 0x84, 6, t) + payload + b")"


def _i16(*values: int) -> bytes:
    return struct.pack(f"<{len(values)}h", *values)


class _ExpansionDevice:
    """Expansion channels from CHS index 2 up, after the Clock channel.

    `channel` defines the next channel and returns its base-side V2/V3
    field, 0x1000 | (index << 3); its +4-side field is that | 4.
    """

    def __init__(self) -> None:
        self.definitions: list[bytes] = []
        self.messages: list[bytes] = []

    def channel(self, name: str, *, decoder: int = 4, width: int = 2, period_us: int = 2000) -> int:
        index = 2 + len(self.definitions)
        self.definitions.append(
            channel(index, name, decoder, width, period_us=period_us, hardware_id=1, hardware_ref=7)
        )
        return 0x1000 | (index << 3)

    def add(self, *messages: bytes) -> None:
        self.messages.extend(messages)

    def build(self) -> bytes:
        return _expansion_device(*self.definitions) + b"".join(self.messages)


def expansion_placement() -> bytes:
    """How V2/V3 fragments form sample groups and where the samples go (issue #196).

    One channel per layout, each named for it; B is the channel's base-side
    field, P = B | 4 its +4-side field, T = 1000 ms (session 500 ms: the
    Clock sample at 500 starts the session). int16 samples (V2 words w0 w1,
    one V3 word) at 2 ms unless stated. These are the streams run through
    AiM's 2026 and 2018 DLLs for issue #196; the expected samples are in
    spec/tests/test_c_placement.py.
    """
    d = _ExpansionDevice()
    v2, v3, i16, t = _raw_v2, _raw_v3, _i16, 1000

    def pair(name: str, **kw) -> tuple[int, int]:
        base = d.channel(name, **kw)
        return base, base | 4

    def two_cycles(b: int, p: int) -> tuple[bytes, ...]:
        """The real shock-pot layout: base V2, V3, +4 V2, twice, then a base V2."""
        return (
            v2(b, t, i16(10, 11)),
            v3(p, i16(20)),
            v2(p, t + 6, i16(30, 31)),
            v2(b, t + 10, i16(40, 41)),
            v3(p, i16(50)),
            v2(p, t + 16, i16(60, 61)),
            v2(b, t + 20, i16(70, 71)),
        )

    b, p = pair("A real2")
    d.add(*two_cycles(b, p))
    b, p = pair("B real10", period_us=10_000)
    d.add(*two_cycles(b, p))
    b, p = pair("C v3first")
    d.add(v3(p, i16(5)), v2(b, t, i16(10, 11)), v3(p, i16(20)), v2(p, t + 6, i16(30, 31)))
    b, p = pair("D dupB")
    d.add(
        v2(b, t, i16(10, 11)),
        v2(b, t + 10, i16(20, 21)),
        v3(p, i16(30)),
        v2(p, t + 16, i16(40, 41)),
    )
    b, p = pair("E dupV3")
    d.add(
        v2(b, t, i16(10, 11)),
        v3(p, i16(20)),
        v3(p, i16(25)),
        v2(p, t + 6, i16(30, 31)),
        v2(b, t + 12, i16(40, 41)),
        v3(p, i16(50)),
        v2(p, t + 18, i16(60, 61)),
    )
    b, p = pair("F noV3")
    d.add(
        v2(b, t, i16(10, 11)),
        v2(p, t + 6, i16(30, 31)),
        v2(b, t + 10, i16(40, 41)),
        v2(p, t + 16, i16(60, 61)),
    )
    b, p = pair("G equalT", period_us=10_000)
    d.add(
        v2(p, t, i16(10, 11)),
        v2(p, t, i16(20, 21)),
        v2(p, t + 10, i16(30, 31)),
        v2(p, t + 40, i16(40, 41)),
    )
    b, p = pair("H regress", period_us=10_000)
    d.add(
        v2(p, t, i16(10, 11)),
        v2(p, t - 10, i16(20, 21)),
        v2(p, t + 10, i16(30, 31)),
        v2(p, t + 40, i16(40, 41)),
    )
    b, p = pair("I baseonly", period_us=10_000)
    d.add(v2(b, t, i16(10, 11)), v2(b, t + 20, i16(20, 21)), v2(b, t + 40, i16(30, 31)))
    b, p = pair("J tailB")
    d.add(v2(p, t, i16(10, 11)), v2(b, t + 10, i16(20, 21)))
    b, p = pair("K tailV3")
    d.add(v2(p, t, i16(10, 11)), v3(p, i16(20)))
    b, p = pair("L v3onbase")
    d.add(
        v2(b, t, i16(10, 11)),
        v3(b, i16(20)),
        v2(p, t + 6, i16(30, 31)),
        v2(b, t + 20, i16(40, 41)),
        v3(b, i16(50)),
        v3(p, i16(60)),
    )
    b, p = pair("M v3thenP")
    d.add(v3(p, i16(5)), v2(p, t, i16(10, 11)), v2(p, t + 10, i16(20, 21)))
    b, p = pair("N p32", decoder=0, width=4)
    d.add(
        v2(b, t, bytes([1, 2, 3, 4])),
        v3(p, bytes([5, 6])),
        v2(p, t + 6, bytes([7, 8, 9, 10])),
        v3(p, bytes([11, 12])),
        v2(b, t + 10, bytes([13, 14, 15, 16])),
        v3(p, bytes([17, 18])),
        v2(p, t + 16, bytes([19, 20, 21, 22])),
    )
    b, p = pair("O p32noV3", decoder=0, width=4)
    d.add(
        v2(b, t, bytes([1, 2, 3, 4])),
        v2(p, t + 6, bytes([7, 8, 9, 10])),
        v2(b, t + 10, bytes([13, 14, 15, 16])),
        v2(p, t + 16, bytes([19, 20, 21, 22])),
    )
    b, p = pair("P p8", decoder=13, width=1)
    for k in range(4):
        s = 16 * k
        d.add(
            v2(b, t + 10 * k, bytes([s + 1, s + 2, s + 3, s + 4])),
            v3(p, bytes([s + 5, s + 6])),
            v2(p, t + 10 * k + 6, bytes([s + 7, s + 8, s + 9, s + 10])),
        )
    b, p = pair("R base8", decoder=13, width=1, period_us=10_000)
    d.add(v2(b, t, bytes([1, 2, 3, 4])), v2(b, t + 50, bytes([5, 6, 7, 8])))
    b, p = pair("R base32", decoder=0, width=4, period_us=10_000)
    d.add(v2(b, t, bytes([1, 2, 3, 4])), v2(b, t + 50, bytes([5, 6, 7, 8])))
    b, p = pair("T mid")
    d.add(
        v2(p, t, i16(10, 11)),
        v3(p, i16(20)),
        v2(b, t + 4, i16(30, 31)),
        v3(p, i16(40)),
        v2(p, t + 10, i16(50, 51)),
    )
    b, p = pair("X orphV3", period_us=10_000)
    d.add(
        v2(p, t, i16(10, 11)),
        v3(p, i16(20)),
        v2(p, t + 40, i16(30, 31)),
        v3(p, i16(40)),
        v2(p, t + 80, i16(50, 51)),
    )
    b, p = pair("Y BV3only")
    d.add(
        v2(b, t, i16(10, 11)),
        v3(p, i16(20)),
        v2(b, t + 10, i16(30, 31)),
        v3(p, i16(40)),
        v2(b, t + 20, i16(50, 51)),
    )
    return d.build()


# Sample periods of expansion_periods' "per<us>" channels, in microseconds.
EXPANSION_PERIODS_US = (2500, 1000, 500, 1500, 999, 0, 20_000)


def expansion_periods() -> bytes:
    """8-byte channels, a V1 and V2 channel, and sample periods (issue #196).

    W8 and W8pair have 8-byte samples, which no V2/V3 group fills. V1thenV2
    gets V1 (c messages (field index << 3 | 4) and V2s in one file order.
    Each per<us> channel, period <us> microseconds, gets the same +4-side
    stream: V2 at T, V3, V2 at T + 100, T + 101 and T + 103. T = 1000 ms,
    session 500 ms. Run through AiM's 2026 and 2018 DLLs for issue #196.
    """
    d = _ExpansionDevice()
    v2, v3, i16, t = _raw_v2, _raw_v3, _i16, 1000
    p = d.channel("W8", decoder=0, width=8, period_us=10_000) | 4
    d.add(
        v2(p, t, bytes([1, 2, 3, 4])),
        v3(p, bytes([5, 6])),
        v2(p, t + 40, bytes([7, 8, 9, 10])),
        v2(p, t + 80, bytes([11, 12, 13, 14])),
    )
    b = d.channel("W8pair", decoder=0, width=8)
    p = b | 4
    d.add(
        v2(b, t, bytes([1, 2, 3, 4])),
        v3(p, bytes([5, 6])),
        v2(p, t + 6, bytes([7, 8, 9, 10])),
        v2(b, t + 10, bytes([11, 12, 13, 14])),
        v2(p, t + 16, bytes([7, 8, 9, 10])),
    )
    b = d.channel("V1thenV2", period_us=10_000)
    p, v1 = b | 4, ((b & 0x0FFF) >> 3 << 3) | 4
    d.add(
        _raw_v1(v1, t, i16(1)),
        v2(p, t, i16(10, 11)),
        v2(p, t + 20, i16(20, 21)),
        _raw_v1(v1, t + 25, i16(2)),
        _raw_v1(v1, t + 60, i16(3)),
        v2(p, t + 50, i16(30, 31)),
        v2(p, t + 70, i16(40, 41)),
    )
    for us in EXPANSION_PERIODS_US:
        p = d.channel(f"per{us}", period_us=us) | 4
        d.add(
            v2(p, t, i16(10, 11)),
            v3(p, i16(20)),
            v2(p, t + 100, i16(30, 31)),
            v2(p, t + 101, i16(40, 41)),
            v2(p, t + 103, i16(50, 51)),
        )
    return d.build()


def _origin_case(*messages: bytes) -> bytes:
    definitions = [
        channel(index, name, 4, 2, period_us=2000, hardware_id=1, hardware_ref=7)
        for index, name in ((2, "Orig"), (3, "Dropped"))
    ]
    return config(*definitions) + b"".join(messages)


def expansion_origins() -> dict[str, bytes]:
    """The session origin with V2s that yield no kept sample (issue #196).

    No other data message: the session clock starts at the first kept
    expansion sample. Orig is index 2 (fields 0x1010 / 0x1014), Dropped
    index 3 (0x1018 / 0x101c); 0x1ff4 encodes index 510, which has no CHS.
    """
    v2, i16 = _raw_v2, _i16
    orig = (v2(0x1014, 1000, i16(10, 11)), v2(0x1014, 1010, i16(20, 21)))
    return {
        "v2-first": _origin_case(*orig),
        "dropped-base-first": _origin_case(v2(0x1018, 900, i16(1, 2)), *orig),
        "regressing-later": _origin_case(orig[0], v2(0x1014, 900, i16(1, 2)), orig[1]),
        "unresolved-first": _origin_case(v2(0x1FF4, 900, i16(1, 2)), *orig),
        "base-emitted-later": _origin_case(v2(0x1010, 900, i16(1, 2)), *orig),
    }


def gps_week() -> bytes:
    gnfi = gps_synth.gnfi_records((1000, 1100))
    return b"".join(
        (
            config(channel(0, "GPS_InlineAcc", 4, 2), channel(1, "GPS_Speed", 4, 2)),
            sample(1000, 0, struct.pack("<h", 23)),
            sample(1000, 1, struct.pack("<h", 45)),
            header(b"GNFI", gnfi[:32]),
            header(b"GPS", gps_synth.gps_record(1000, week=2200, itow=604_799_900)),
            header(b"GPS1", gps_synth.gps_record(1100, week=2201, itow=0, fix=0)),
            header(b"GNFI", gnfi[32:]),
            header(b"GPS", gps_synth.gps_record(1200, week=2201, itow=100, vel_cms=(0, 500, 0))),
            header(b"GPS", gps_synth.gps_record(1300, week=2201, itow=100, vel_cms=(0, 700, 0))),
            sample(1500, 0, struct.pack("<h", 67)),
        )
    )


def voltage_from_official() -> bytes:
    raw = bytearray(OFFICIAL.read_bytes())
    chs = xrk_patch.chs_frames(raw)["External Voltage"]
    index = struct.unpack_from("<H", raw, chs["pstart"])[0]
    offsets = xrk_patch.s_message_offsets(raw, index, 2)
    values = (0x0000, 0x8000, 0x0001, 0x8001, 0x7BFF, 0x7C00, 0xFC00, 0xFD01, 0x7180)
    assert len(offsets) >= len(values), "official voltage samples missing"
    for offset, value in zip(offsets, values):
        struct.pack_into("<H", raw, offset + 8, value)
    return bytes(raw)


def inputs() -> dict[str, bytes]:
    base = config(channel(0, "Measured", 4, 2))
    begin = sample(1000, 0, b"\x01\x00")
    end = sample(1110, 0, b"\x02\x00")
    good = base + begin + end
    bad_checksum = bytearray(header(b"RCR", b"Wrong checksum\0"))
    bad_checksum[-3] ^= 1
    overlaps = mixed_streams()
    zlib_default = zlib.compress(good)
    return {
        "decoders.xrk": decoder_inputs(0),
        "decoders-volts.xrk": decoder_inputs(149),
        "fp16-all-bits.xrk": fp16_inputs(),
        "manual-gear.xrk": manual_gear(),
        "interleaved-streams.xrk": overlaps,
        "interleaved-streams.xrz": zlib.compress(overlaps),
        "separate-streams.xrk": separate_streams(),
        "padded-burst.xrk": config(channel(0, "Padded burst", 4, 4))
        + burst(1000, 0, (b"\x01\0\x63\0", b"\x02\0\x62\0", b"\x03\0\x61\0")),
        "mixed-conflict.xrk": base + begin + burst(1000, 0, (b"\x03\0", b"\x04\0")) + end,
        "name-collision.xrk": name_collision(),
        "config-restart.xrk": restart(),
        "expansion.xrk": expansion_cases(),
        "expansion-reordered-ids.xrk": expansion_reordered_ids(),
        "expansion-missing-chs.xrk": expansion_missing_chs(),
        "expansion-sample-sizes.xrk": expansion_sample_sizes(),
        "expansion-placement.xrk": expansion_placement(),
        "expansion-periods.xrk": expansion_periods(),
        **{f"expansion-origin-{k}.xrk": raw for k, raw in expansion_origins().items()},
        "gps-week.xrk": gps_week(),
        "laps.xrk": base
        + begin
        + lap(12, 200, 1100)
        + lap(12, 201, 1101)
        + lap(13, 125, 1225, segment=1)
        + lap(14, 250, 1600, version=2)
        + end,
        "lap-gap.xrk": base + begin + lap(12, 200, 1100) + lap(15, 250, 1600) + end,
        "zero-period.xrk": config(channel(0, "No rate", 4, 2, period_us=999))
        + burst(900, 0, (b"\x03\x00", b"\x04\x00"))
        + begin
        + end,
        "bad-checksum.xrk": base + begin + bytes(bad_checksum) + end,
        "short-tail.xrk": good + sample(1200, 0, b"\x03\x00")[:-1],
        "compressed.xrk": good,
        "compressed-01.xrz": zlib.compress(good, level=0),
        "compressed-5e.xrz": zlib.compress(good, level=2),
        "compressed-9c.xrz": zlib_default,
        "compressed-da.xrz": zlib.compress(good, level=9),
        "compressed-short.xrz": zlib_default[:-3],
        "compressed-bad-adler.xrz": zlib_default[:-1] + bytes([zlib_default[-1] ^ 1]),
        "official-voltage.xrk": voltage_from_official(),
        "metadata-encoding.xrk": base
        + begin
        + header(b"RCR", "山田".encode("utf8") + b"\0")
        + header(b"VEH", b"Caf\xe9\0")
        + header(b"VTY", b"Control\0")
        + end,
        "other-decoders.xrk": config(
            channel(0, "Measured", 4, 2),
            channel(1, "AiM Exp CAN", 42, 38),
            channel(2, "GPS Status", 43, 4),
        )
        + begin
        + sample(1010, 1, bytes(range(38)))
        + sample(1020, 2, b"\x01\x02\x03\x04")
        + end,
    }


def control_xrk(data: bytes, token: bytes = b"GPS") -> bytes:
    """Wrap synthetic observations with the public sample's logger source."""
    size = gps_synth.GPS_RECORD_SIZE
    return (
        config(channel(0, "Test", 4, 2))
        + OFFICIAL.read_bytes()[5192:5340]
        + sample(1000, 0, bytes(2))
        + b"".join(header(token, data[i : i + size]) for i in range(0, len(data), size))
        + sample(1200, 0, bytes(2))
    )


def src_controls() -> dict[str, bytes]:
    """Insert the official logger source frame after the first configuration only."""
    source = OFFICIAL.read_bytes()[5192:5340]
    assert source == header(b"SRC", source[12:-8])
    controls = {}
    for name, raw in inputs().items():
        if not name.endswith(".xrk") or name == "official-voltage.xrk":
            continue
        start = raw.index(b"<hCNF")
        size = struct.unpack_from("<I", raw, start + 6)[0]
        end = start + 12 + size + 8
        controls[name] = raw[:end] + source + raw[end:]

    controls["interleaved-streams.xrz"] = zlib.compress(controls["interleaved-streams.xrk"])
    payload = controls["compressed.xrk"]
    for suffix, level in (("01", 0), ("5e", 2), ("9c", 6), ("da", 9)):
        controls[f"compressed-{suffix}.xrz"] = zlib.compress(payload, level)
    default = controls["compressed-9c.xrz"]
    controls["compressed-short.xrz"] = default[:-3]
    controls["compressed-bad-adler.xrz"] = default[:-1] + bytes([default[-1] ^ 1])
    return controls


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output_dir", type=Path)
    parser.add_argument("--gps-controls", action="store_true", help="emit GPS DLL controls")
    parser.add_argument("--src-controls", action="store_true", help="emit only SRC controls")
    args = parser.parse_args()
    output = args.output_dir.resolve()
    output.mkdir(parents=True, exist_ok=True)
    if args.gps_controls:
        cases = {f"{name}.xrk": control_xrk(data) for name, data in gps_synth.controls().items()}
    else:
        cases = src_controls() if args.src_controls else inputs()
    for name, raw in cases.items():
        filename = Path(name)
        case_id = f"syn-{filename.stem}-{filename.suffix[1:]}"
        if args.src_controls:
            case_id = "src-" + case_id
            filename = Path(case_id + filename.suffix)
        path = output / filename
        path.write_bytes(raw)
        print(
            json.dumps(
                {
                    "id": case_id,
                    "path": str(path),
                    "sha256": hashlib.sha256(raw).hexdigest(),
                    "size": len(raw),
                }
            )
        )


if __name__ == "__main__":
    main()
