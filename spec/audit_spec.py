"""Project Construct results onto the public LogFile representation for an audit."""

from pathlib import Path

import pyarrow as pa

from libxrk import GPS_CHANNEL_NAMES, ChannelMetadata, LogFile
from libxrk._aim_xrk_rs import process_gps
from spec.xrk_format import LOGGER_MODELS, parse_xrk_file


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


def normalize_spec(parsed, path: str | Path, gps_input=None) -> LogFile:
    """Use the Construct streams (V2/V3 expansion channels included), then finish GPS."""
    names = parsed.channel_display_names(GPS_CHANNEL_NAMES if parsed.gps_payloads else ())
    times = parsed.channel_timecodes()
    values = parsed.channel_values()
    if gps_input is None:
        gps_input = parsed.gps_input()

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
