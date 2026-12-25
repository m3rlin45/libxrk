"""Paired logger source controls for the DLL audit."""

import zlib

from .synthetic_cases import OFFICIAL, inputs, src_controls


def test_src_controls_preserve_original_streams():
    originals = inputs()
    controls = src_controls()
    assert controls.keys() == originals.keys() - {"official-voltage.xrk"}
    source = OFFICIAL.read_bytes()[5192:5340]
    for name, raw in controls.items():
        if name.endswith(".xrk"):
            assert raw.count(source) == 1
            assert raw.replace(source, b"", 1) == originals[name]
        else:
            decoder = zlib.decompressobj()
            damaged = name == "compressed-bad-adler.xrz"
            if damaged:
                raw = raw[:-1] + bytes([raw[-1] ^ 1])
            expected = (
                "interleaved-streams.xrk" if name.startswith("interleaved") else "compressed.xrk"
            )
            assert decoder.decompress(raw) == controls[expected]
            assert decoder.eof == (name != "compressed-short.xrz")
