# AIM XRK Format — Unknown Regions Catalog

This document catalogs every byte range in the XRK format that has not been
fully reverse-engineered. For each unknown region, we document:
- **Location**: Message type and byte offset
- **Observed values**: What we've seen across test files
- **Hypothesis**: Best guess at the field's purpose
- **Status**: Whether it's actively investigated

## CHS (Channel Definition, 112 bytes)

The CHS payload is the most complex message type. Of 112 bytes, the following
regions have known purpose but unknown exact semantics:

### [2:4] Padding (2 bytes)
- **Observed**: Always `00 00` across all test files (SFJ, 86, aim_official)
- **Hypothesis**: Reserved/padding
- **Status**: Validated as zero in all 8 test files

### [4:6] Hardware ID (uint16)
- **Observed**: 0 for most channels; non-zero only for GPS-related channels
- **Hypothesis**: Hardware reference ID, used for GPS module identification
- **Status**: Partially understood; non-GPS values always 0

### [8:12] Hardware Reference (uint32)
- **Observed**: 0 for most channels; non-zero only when hardware_id is non-zero
- **Hypothesis**: Extended hardware reference for GPS module
- **Status**: Correlates with hardware_id

### [13] `maybe_display_format` (uint8)
- **Observed values**: 0, 1, 6, 9, 11, 13, 14, 17, 18, 19, 26, 128, 130, 169
- **Role**: Part of the channel function lookup key.
  When combined with `unit_type_byte` [12], this pair determines the RS3
  "Function" label (e.g., "Temperature", "Engine RPM", "Lateral Acceleration").
  Value 0 is the default for generic CAN/ECU channels; non-zero values are
  AIM-assigned function categories (IMU axes, shock pots, etc.).
- **Status**: Partially decoded — used in `_function_map` / `resolve_function()`
  lookup table alongside `unit_type_byte` and `maybe_config_flags`.

### [14:16] `maybe_config_flags` (uint16)
- **Observed values**: Various bit patterns (0, 1, 4, 6, 128, 519, 1024, 1286, 4096)
- **Role**: Acts as a tiebreaker for the channel function lookup in the single
  ambiguous case `(display_format=0, unit_type_byte=0x11)`:
  - `config_flags=0` → "Temperature"
  - `config_flags=1` → "Device Temperature" (internal logger sensor)
- **Status**: Partially decoded for function disambiguation

### [17:20] Padding (3 bytes)
- **Observed**: Always `00 00 00`
- **Status**: Validated as zero

### [21:24] Padding (3 bytes)
- **Observed**: Always `00 00 00`
- **Status**: Validated as zero

### [56:64] Padding (8 bytes)
- **Observed**: Always all zeros
- **Status**: Validated as zero

### [68:70] Data Offset (uint16)
- **Observed**: Sequential offsets within group
- **Hypothesis**: Byte offset of this channel's data within a group's packed payload
- **Status**: Understood; used by group message unpacking

### [70:72] Padding (2 bytes)
- **Observed**: Always `00 00`
- **Status**: Validated as zero

### [73:76] Padding (3 bytes)
- **Observed**: Always `00 00 00`
- **Status**: Validated as zero

### [80] Device Node ID (uint8)
- **Observed values**: 0, 1, 2
- **Hypothesis**: CAN bus node address or expansion device index
- **Status**: Correlates with expansion device presence

### [81] `maybe_device_flags` (uint8)
- **Observed values**: 0x00, 0x02, 0x10
- **Hypothesis**: Device capability flags
- **Status**: Three distinct values seen; meaning unknown

### [82:84] Padding (2 bytes)
- **Observed**: Always `00 00`
- **Status**: Validated as zero

### [84] `maybe_output_type` (uint8)
- **Observed values**: 1, 4, 6, 0xFF
- **Hypothesis**: Output format or display mode selector
- **Status**: Four distinct values; not correlated with other fields

### [85:88] Padding (3 bytes)
- **Observed**: Always `00 00 00`
- **Status**: Validated as zero

### [88:92] Display Index (uint32)
- **Observed values**: 0-based sequential, or 0xFFFFFFFF
- **Hypothesis**: Index for display ordering; 0xFFFFFFFF = virtual/hidden channel
- **Status**: Partially understood

### [92] `maybe_output_size` (uint8)
- **Observed values**: 0, 2, 4, 8
- **Hypothesis**: Output data size (for display or CAN transmission?)
- **Status**: Values correlate loosely with data_size

### [93:96] Padding (3 bytes)
- **Observed**: Always `00 00 00`
- **Status**: Validated as zero

## CAL (Calibration, variable size)

### [0:8] Prefix (8 bytes)
- **Observed**: Various patterns, often starts with `FF FF`
- **Hypothesis**: Channel reference or calibration ID
- **Status**: Not decoded

### [8:12] `u32_8` (uint32)
- **Observed**: Always 1
- **Hypothesis**: Calibration version or flag
- **Status**: Constant across all test files; expected to be 1

### [12:20] Padding (8 bytes)
- **Observed**: Various patterns
- **Hypothesis**: May contain additional calibration parameters
- **Status**: Not decoded

### [20:24] `type` (uint32)
- **Observed**: 1 (two-point) and 20 (IMU bias) in every local file: 334 and
  5868 records over an 812-file corpus
- **Reported**: 33, twice in a MyChron 5S file that also has two unconfigured
  inputs named `NONE_0` and `NONE_3` (issue #81). No file with it is
  available; issue #176 asks for one.
- **Status**: Types other than 1 and 20 are not decoded. Their `type` and the
  two floats at [24:32] are reported in `metadata["Calibrations"]` as read, and
  both backends print `unexpected CAL type`. Calibration records never change
  sample values: patching a fixture's type-1 records to 33 leaves every
  channel identical in both backends and in the AIM DLL.

## GNFI (32 bytes)

### [4:32] Unknown (28 bytes)
- **Observed**: Various patterns, appears to contain logger state data
- **Hypothesis**: Internal logger diagnostics (temperature, voltage, etc.)
- **Status**: Only timecode at [0:4] is used; rest is unexplored

## GPSR (GPS Receiver, 36 bytes)

### [0:4] Prefix (4 bytes)
- **Observed**: Various patterns
- **Hypothesis**: GPS module configuration
- **Status**: Not decoded

### [8:22] Middle section (14 bytes)
- **Observed**: Various patterns
- **Hypothesis**: GPS configuration parameters
- **Status**: Not decoded

### [24:32] Post section (8 bytes)
- **Observed**: Various patterns
- **Status**: Not decoded

### [32:36] `u32_32` (uint32)
- **Observed**: 410 (`0x019A`) in every local test file, independent of receiver type
  and logger: SFJ sessions with the internal receiver (`iGPS`, channel index 37/38),
  the 86 file with an external receiver (`GPS`, channel index 109), and the KK-SII
  Tsukuba files with an external receiver (`GPS`, channel index 96), across sessions
  from several years. Those files each carry exactly one GPSR record, placed
  immediately before CAL. A Rush SR session logged 2025-09-27 carries nine GPSR
  records with 688144 (`0x000A8010`) and 688391 (`0x000A8107`) in this field, with
  the same GPS channels at the same 25 Hz as the files that carry 410, and the
  decoded channel data is unaffected.
- **Structure**: Read as two little-endian uint16s the three values are
  (410, 0), (32784, 10) and (33031, 10). The two Rush SR values share the high
  word and both have bit 15 set in the low word; 410 does not. This may be two
  fields, or a flags word plus a small counter, but three distinct values are too
  few to tell. It may also be a logger firmware or configuration variant.
- **Vendor behaviour** (from disassembly of RaceStudio 3, reported in
  [#103](https://github.com/m3rlin45/libxrk/pull/103)): the GPSR record has exactly
  one consumer in RS3, the `.sall` header parser `CParserAiM_2Gv4::FoundTagEvent`,
  where the literal `GPSR` tag string has a single cross-reference. That branch
  compares the tag and pushes the record into a list verbatim (payload pointer and
  length copied as-is); no payload field is parsed. It also performs no length
  validation, unlike sibling branches that check `len == 0x10` / `len == 0x14`
  ("Bad speed sensor struct len"), so the parser tolerates variable GPSR records.
  `0x19A` appears as a compare constant zero times in the binary; the only hits
  are unrelated MFC control IDs. AiM's XRK-2-DRK log converter ships the same
  `CParserAiM_2Gv4` code and also stores the record raw.
- **Hypothesis**: Not a constant and not consumed by AiM's own software. The
  earlier guess of a GPS message rate or protocol version does not fit a value that
  differs between GPSR records within one session.
- **Status**: Not decoded. The spec, Cython and Rust parsers all read it as a
  uint32 and carry it as `u32_32` without interpreting it, and no value triggers a
  warning. Full 36-byte dumps of GPSR records from loggers that emit values other
  than 410, with logger model, firmware and GPS module, would help.

## GRP (Group, 4 + 2n bytes)

### Member list longer than the channel table (MyChron 5S)

Every field of a `GRP` is understood (`index`, `count`, `count` channel
indices), but on MyChron 5S recordings (Logger Model ID 822, three files from
one logger, 31 May 2025; issue #80) the content is not a usable member list:
`index` 1, `count` 3945, members 16, 17, 18, ... 3960 in sequence, in a file
whose `CNF` defines channels 0..71. The frame is intact (7894-byte payload,
checksum valid) and no `(G` message in the file refers to the group. Why the
logger writes it, and whether 16 and 3945 mean anything, is unknown; a
MyChron 5S2T (model 813) from the same reporter is said not to do it. The
members are carried as parsed (`GRPPayload.channel_indices`) and those
without a `CHS` take no part in decoding (`companion.md` section 3, "A GRP no
G message uses").

## idn (Logger Identity, 56 bytes)

### [2:6] Padding (4 bytes)
- **Observed**: Various patterns
- **Hypothesis**: Additional hardware identifiers
- **Status**: Not decoded

### [10:56] Remaining (46 bytes)
- **Observed**: Various patterns
- **Hypothesis**: Firmware version, configuration, serial data
- **Status**: Only model_id [0:2] and logger_id [6:10] are extracted

## SRC (Source, variable)

The SRC message wraps an embedded idn with a 6-byte header:
- [0:3]: Token string "idn"
- [3]: Version byte
- [4:6]: Length (uint16)
- [6:62]: idn payload

### [62:end] Remaining bytes
- **Status**: Not used

## LAP version 2 (32 bytes)

The spec's LAPPayload models the 20-byte version-0/1 layout. The AIM
official sample (`tests/test_data/aim_official/test.xrk`) carries LAP
messages with `version=2` and a **32-byte** payload. Observations from
that file (33 messages, 3 segments × 11 laps):

- [0:20]: Same field positions as v1, **except** [16:20] is *not* the
  absolute lap end time — its value tracks the lap duration [4:8]
  (always a few ms smaller), purpose unknown.
- [20:24]: uint32, always 0. **Status**: not decoded.
- [24:28]: uint32, small bit patterns (`0x0103`, `0x0203`, `0x010203`,
  `0x0306`). **Hypothesis**: per-segment flags. **Status**: not decoded.
- [28:32]: uint32, **absolute lap end time [ms]** on the logger clock.
  `[28:32] - duration` of the first LAP message equals the minimum data
  timecode of the file (verified: 46957 − 46946 = 11 = min data tc),
  i.e. this field plays the role that [16:20] plays in v1.
  **Status**: decoded; implemented by the spec (`LAPPayload.end_time`
  Computed field) and by both backends, discriminated by payload length.
  Round-trip coverage: `TestLAPRoundTrip.test_lap_v2_round_trip`.

## ODO (Odometer, n×64 bytes)

Each 64-byte record:
- [0:16]: Name (null-terminated ASCII)
- [16:20]: Time (uint32, seconds)
- [20:24]: Distance (uint32, meters)
- [24:64]: **Unknown** (40 bytes)
  - **Observed**: Contains non-zero data for Fuel records
  - **Hypothesis**: Fuel-specific metrics (consumption rate, remaining fuel)
  - **Status**: Fuel records are excluded from parsing due to unknown encoding

## TRK (Track, 44+ bytes)

### [32:36] Padding (4 bytes)
- **Observed**: Various patterns
- **Hypothesis**: Track configuration flags
- **Status**: Not decoded

### [44:end] Remaining bytes
- **Observed**: Present in some files
- **Hypothesis**: Additional track geometry (sector markers?)
- **Status**: Not decoded

## (c) Expansion Data Messages

Three variants coexist. The `(unk1, unk4)` pair at offsets [2] and [6] acts
as a variant tag; `unk3` at [5] is `0x84` in all known variants.

| Variant | `unk1` | `unk4` | Total size | Payload           | Timecode |
|---------|:------:|:------:|:----------:|-------------------|----------|
| V1      | 0x00   | 0x06   | 12 + N     | N bytes, CHS-sized | Embedded at offset 7 (4 bytes) |
| V2 long | 0x00   | 0x08   | 16         | 4 bytes (2 × fp16 on observed loggers) | Embedded at offset 7 (4 bytes) |
| V3 short| 0x01   | 0x02   | 10         | 2 bytes (1 × fp16 on observed loggers) | None: its samples take the time of the V2 of their group |

### `channel_field` (uint16 at offsets [3:5])

**V1** uses `channel_index = channel_field >> 3`, with the low 3 bits always
equal to 0x4.

**V2 and V3** carry bits above the index (`0x1` in the top nibble on
every observed logger, e.g. `0x12ac`), and the low 3 bits are `0` or `4`
(base or +4 side of a pair, below), so `>> 3` alone does not give the
index. The low 12 bits do: a V2/V3 field encodes CHS index
`(channel_field & 0x0FFF) >> 3` (`spec.xrk_format.expansion_channel_index`,
issue #195). The field resolves to that index if a CHS with that index
exists; there is no other condition (not the decoder, the sample size,
`source_channel_id`, `hardware_ref` or sample period). A field with no
CHS is unresolved and ignored entirely: its messages keep
`channel_index = -1`, have no pending state, complete no group, yield no
sample and are no session-origin candidate, and no other field moves onto a
different channel because of it.

AiM's 2026 DLL (hand-built streams) confirms resolution with no condition
beyond the CHS existing, and the decode of uint8, int16, uint16, int32 and
float32 samples with the channel's decoder (it returns int32 values rounded
to float32; libxrk keeps them exact).

On the issue68 and issue84 loggers:

| `channel_field`      | `(f & 0x0fff) >> 3` | CHS name     | source ID |
|----------------------|--------------------:|--------------|----------:|
| `0x1290` / `0x1294`  | 82                  | LR_Shock_Pot | 2         |
| `0x1298` / `0x129c`  | 83                  | RR_Shock_Pot | 3         |
| `0x12ac`             | 85                  | LateralAcc   | 21        |
| `0x12b4`             | 86                  | InlineAcc    | 20        |
| `0x12bc`             | 87                  | VerticalAc   | 22        |
| `0x12e8` / `0x12ec`  | 93                  | LF_Shock_Pot | 2         |
| `0x12f0` / `0x12f4`  | 94                  | RF_Shock_Pot | 3         |

AiM's DLL returns the values of `0x12ac` as LateralAcc and those of
`0x12b4` as InlineAcc, every ordered value on both fixtures. An earlier
rule assigned fields to CHS channels by position (fields in ascending order
against `decoder_type=20`, `source_type=1`, `hardware_id ≠ 0` channels
sorted by `(hardware_ref, source_channel_id)` and split by sample period);
the source IDs 21, 20, 22 made it swap LateralAcc and InlineAcc (#195).

### Sample groups and sample times (issue #196)

V2 and V3 messages are fragments of **sample groups**, put together per CHS
channel (not per field) in file order, across every field that resolves to
the channel (`spec.xrk_format._expansion_message`):

1. A channel has at most one pending V2 (its timecode T and 4 payload bytes)
   and at most one pending V3 (2 payload bytes).
2. A V2 is retained only if no V2 is pending; a V3 only if no V3 is pending.
   A message that is not retained is dropped, but still counts for step 3.
   A V3 may come before its V2, and on either field of a pair.
3. Then, if the message's `channel_field` has bit 2 set (`& 4`, the "+4"
   side: low nibble 4 or c) and a V2 is pending, the group is complete: it
   is emitted and both pending slots are cleared. A message on a field with
   bit 2 clear (the base side, low nibble 0 or 8) never completes a group.
4. The group's bytes are the V2 payload followed by the pending V3's, if
   any (4 or 6 bytes). With z the channel's sample size (`CHS.data_size`):
   if z is 0 or the byte count is not a multiple of z, the group has no
   sample (it is still consumed). Otherwise it is k = bytes / z samples
   s0 .. s(k-1), and in time order they are s1, ..., s(k-1), s0
   (`spec.xrk_format.expansion_group_samples`). For z = 2: V2 word 1, the
   V3 word, V2 word 0.
5. Sample j (time order, from 0) is at logger time T + j × Mms, Mms = the
   CHS period in whole ms (`sample_period_us // 1000`), the convention of
   `(M` bursts (companion.md section 4). There is no other offset.
6. Each sample goes through the channel's `(c` accumulator, the one its V1
   messages use (companion.md section 3): it is kept iff its time is
   strictly later than the last kept sample's. So V1 and V2/V3 messages of
   a channel interleave in file order through one filter.
7. A group still pending at the end of the file is dropped.

A V2 or V3 that yields no kept sample does not move the session origin
(companion.md section 2): the channel's first kept sample is its candidate,
not a V2 header timecode.

On the issue68 and issue84 loggers the shock pots are base/+4 pairs at
2 ms, written base V2, V3 on +4, +4 V2, ...: the base V2 and the V3 form a
3-sample group, and the +4 V2, dropped while the base V2 is pending,
completes it; the next +4 V2 is a 2-sample group of its own. The
accelerometers are single +4 fields at 10 ms, one 2-sample group per V2.
Where consecutive groups overlap in time, only the later part of the later
group is kept.

**What is verified, and how.**

| Statement | Evidence |
|---|---|
| Steps 1-7 and the origin rule, on the real layouts | AiM's DLL (2026 and 2018 builds) on the issue68 and issue84 fixtures: all 7 expansion streams of each equal the DLL's (session ms, value) arrays exactly (983,976 and 544,948 samples), with the session clock from `time_offset()`. That needs the state per channel, not per field, and "strictly later", not "not earlier". |
| Each step in isolation: V3 before V2, duplicate V2 and V3, a +4 V2 arriving while a base V2 is pending, base-only fields, V3 on a single field or on the base field, a +4 field with only V3s, unfinished tails, equal and regressing timecodes, 1-, 2-, 4- and 8-byte samples with and without V3, V1 and V2 on one channel, Mms 0, 1, 2, 10, 20 | Hand-built streams through both DLL builds (`spec/tests/test_c_placement.py`, `test_c_resolution.py`) |
| The origin rule (a dropped base V2, a regressing V2 and an unresolved V2, each the earliest, do not move the origin; a base V2 completed by a later +4 V2 does) | Hand-built streams, both DLL builds |
| Integer ms for a period that is not a whole number of ms | **libxrk's own choice.** The DLL times such channels in microseconds (a 2.5 ms channel's samples at T + 2.5 ms, ...); libxrk truncates the period as it does for `(M` bursts (#147, #148). No observed logger has such an expansion channel. |
| Pending groups across a `CNF` | Not tested. Each implementation leaves pending groups as they are at a CNF; the accumulators' own CNF handling is #149 / #158. |

An earlier placement put samples 2 ms apart, 4 ms before the V2 timecode,
resolved collisions by a priority table and synthesized V3 timecodes; it
matched the DLL's values but not its times, and kept 96 (#68) and 52 (#84)
shock-pot samples the DLL does not.
