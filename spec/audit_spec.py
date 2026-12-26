"""Project Construct results onto the public LogFile representation for an audit."""

from collections import defaultdict
from hashlib import sha256
from pathlib import Path

import numpy as np
import pyarrow as pa

from libxrk import GPS_CHANNEL_NAMES, ChannelMetadata, LogFile
from libxrk._aim_xrk_rs import process_gps
from spec.xrk_format import (
    LOGGER_MODELS,
    decode_channel_values,
    expansion_sample_slots,
    expansion_samples,
    parse_xrk_file,
)


_SESSION_STRINGS = {
    "RCR": "Driver",
    "VEH": "Vehicle",
    "TMD": "Log Date",
    "TMT": "Log Time",
    "VTY": "Session",
    "CMP": "Series",
    "NTE": "Long Comment",
}
_EXPANSION_STRINGS = {
    "DBUN": "Bus Unit",
    "DBUT": "Bus Type",
    "DVER": "Version",
    "MANL": "Manufacturer",
    "MODL": "Model",
}
_INTERNAL_CHANNELS = {"StrtRec", "Master Clk"}


def _spec_metadata(parsed, names, exposed):
    by_token: dict[str, list] = {}
    for message in parsed.header_messages():
        by_token.setdefault(message.token_str(), []).append(message)

    def last(token):
        messages = by_token.get(token)
        return messages[-1].payload if messages else None

    metadata = {
        key: value for token, key in _SESSION_STRINGS.items() if (value := last(token)) is not None
    }
    if (track := last("TRK")) is not None:
        metadata["Venue"] = track.name
    for name, record in (last("ODO") or {}).items():
        if name.startswith("Fuel"):
            continue
        seconds = record["time"]
        metadata[f"Odo/{name} Distance (km)"] = record["dist"] / 1000
        metadata[f"Odo/{name} Time"] = (
            f"{seconds // 3600}:{seconds // 60 % 60:02}:{seconds % 60:02}"
        )

    identity = None
    for message in parsed.header_messages():
        if message.token_str() in {"idn", "SRC"} and message.payload is not None:
            identity = message.payload
    if identity is not None:
        metadata["Logger ID"] = identity.logger_id
        metadata["Logger Model ID"] = identity.model_id
        metadata["Logger Model"] = LOGGER_MODELS.get(identity.model_id)
    if (device := last("NDV")) is not None:
        metadata["Device Name"] = device
    if (receiver := last("GPSR")) is not None:
        metadata["GPS Receiver"] = receiver.type

    devices = []
    for message in by_token.get("ENF", []):
        if message.payload is None:
            continue
        device = {}
        for token, key in _EXPANSION_STRINGS.items():
            if fields := message.payload.messages_by_token(token):
                device[key] = fields[-1].payload
        if device:
            devices.append(device)
    slaves = [m.payload for m in by_token.get("iSLV", []) if m.payload is not None]
    for device, identity in zip(devices, slaves):
        device["Logger ID"] = identity.logger_id
        device["Model ID"] = identity.model_id
    if devices:
        metadata["Expansion Devices"] = devices

    for message in by_token.get("RACM", []):
        if message.payload is not None and message.payload.mode == "string":
            metadata["Race Mode"] = message.payload.value
    if (vet := last("VET")) is not None:
        metadata["Vehicle Electronics Type"] = vet.value

    cal_names = {
        (parsed.channels[index].cal_value_1, parsed.channels[index].cal_value_2): names[index]
        for index in sorted(exposed)
    }
    calibrations = []
    for message in by_token.get("CAL", []):
        if (entry := message.payload) is None:
            continue
        calibration = {key: entry[key] for key in ("type", "raw_1", "raw_2")}
        if entry.type == 1:
            calibration.update(output_1=entry.output_1, output_2=entry.output_2)
        if (name := cal_names.get((entry.raw_1, entry.raw_2))) is not None:
            calibration["channel"] = name
        calibrations.append(calibration)
    if calibrations:
        metadata["Calibrations"] = calibrations
    return metadata


def _expansion_streams(parsed):
    """Project documented V1/V2/V3 priorities from Construct's resolved messages.

    The Construct sample accessors currently omit V2/V3. The wire rules also
    exercised in TestIssue68SpecVsBackends reconstruct the rows from each
    resolved message; keep the original bytes for the bulk decoder.
    """
    mapping = parsed.expansion_channel_map
    if not mapping:
        return {}
    indices = set(mapping.values())
    paired = {index for field, index in mapping.items() if mapping.get(field ^ 4) == index}
    rows: dict[int, dict[int, tuple[bytes, int]]] = defaultdict(dict)

    def insert(index, timestamp, sample, priority):
        store = rows[index]
        current = store.get(timestamp)
        if current is None or current[1] < priority:
            store[timestamp] = (sample, priority)

    for message in parsed.messages:
        if message.msg_type != "c":
            continue
        record = message.parsed
        index = record["channel_index"]
        if index not in indices:
            continue
        timestamp, data = record["timecode"], record["data"]
        width = parsed.channel_sizes[index]
        variant = record["variant"]
        if variant == "V1":
            insert(index, timestamp, data[:width], 3)
            continue
        if variant == "V3" and timestamp < 0:
            continue
        samples = expansion_samples(variant, data, width)
        if variant == "V2" and index not in paired:
            # Orphan: in time order, 2 ms apart ending at the timecode, priority 3
            # (V2[0]@tc, V2[1]@tc-2 for 2-byte samples): a constant shift from the
            # readers' placement, which the comparison aligns.
            offsets, priority = [-2 * (len(samples) - 1 - j) for j in range(len(samples))], 3
        else:
            base_side = not record["channel_field"] & 4
            offsets, priority = expansion_sample_slots(variant, base_side, width)
        for offset, sample in zip(offsets, samples):
            insert(index, timestamp + offset, sample, priority)
    return rows


def normalize_spec(parsed, path: str | Path, expansion_details=None, gps_input=None) -> LogFile:
    """Use Construct streams and documented expansion rules, then finish GPS."""
    names = parsed.channel_display_names(GPS_CHANNEL_NAMES if parsed.gps_payloads else ())
    times = parsed.channel_timecodes()
    values = parsed.channel_values()
    if gps_input is None:
        gps_input = parsed.gps_input()
    for index, rows in _expansion_streams(parsed).items():
        timestamps = sorted(rows)
        definition = parsed.channels[index]
        samples = decode_channel_values(
            b"".join(rows[timestamp][0] for timestamp in timestamps),
            definition,
            parsed.channel_sizes[index],
        )
        if samples is None:
            continue
        if expansion_details is not None:
            stock = values.get(index)
            projection = {
                "stock_accessor_rows": len(stock) if stock is not None else 0,
                "projected_rows": len(samples),
                "overrode_stock_rows": stock is not None,
            }
            if stock is not None:
                projection["stock_value_sha256"] = sha256(stock.tobytes()).hexdigest()
                projection["stock_timecode_sha256"] = sha256(times[index].tobytes()).hexdigest()
            expansion_details[names[index]] = projection
        times[index] = np.array(timestamps, dtype=np.int64) - gps_input["time_offset"]
        values[index] = samples

    channels = {}
    exposed = set()
    for index in sorted(values):
        definition = parsed.channels[index]
        if definition.name in _INTERNAL_CHANNELS or not len(values[index]):
            continue
        metadata = ChannelMetadata(
            units=definition.units if definition.data_size != 1 else "",
            dec_pts=definition.dec_pts,
            interpolate=definition.interpolate,
            function=definition.function,
            source_type=definition.source_type,
            source_channel_id=definition.source_channel_id,
            device_tag=definition.device_tag_str,
            cal_value_1=definition.cal_value_1,
            cal_value_2=definition.cal_value_2,
            display_range_min=definition.display_range_min,
            display_range_max=definition.display_range_max,
        )
        name = names[index]
        samples = pa.array(values[index])
        schema = pa.schema(
            [
                pa.field("timecodes", pa.int64()),
                pa.field(name, samples.type, metadata=metadata.to_field_metadata()),
            ]
        )
        channels[name] = pa.Table.from_arrays([pa.array(times[index]), samples], schema=schema)
        exposed.add(index)

    rows = [
        (row["num"], row["start_time"], row["end_time"], row["lap_type"])
        for row in parsed.lap_table()
    ]
    gps, laps = process_gps(laps=rows, **gps_input)
    channels.update(gps)
    return LogFile(channels, laps, _spec_metadata(parsed, names, exposed), str(path))


def load_spec(path: str | Path) -> LogFile:
    """Parse the full input with Construct and return its normalized output."""
    return normalize_spec(parse_xrk_file(path), path)
