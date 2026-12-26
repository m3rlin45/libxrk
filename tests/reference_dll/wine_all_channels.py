#!/usr/bin/env python
"""Dump every sample of every channel from the official AIM DLL.

Designed to run in Wine Python (no external dependencies). Meant for small
hand-built files: the output holds every sample of the file.

Usage:
    WINEDEBUG=-all wine python.exe Z:/.../wine_all_channels.py Z:/path/file.xrk [dll_path]

Output is JSON to stdout: {channel name: {"t_ms": [...], "v": [...]}} in the
DLL's channel order, with times in milliseconds (the DLL reports seconds).
Names are the DLL's own (the 2026 build may append " (not logged)").

NOTE: the DLL writes scratch files next to its input (an .xrz input gets a
sibling .xrk); callers should point it at a copy in a temp directory.
"""

import ctypes
from ctypes import POINTER, c_char_p, c_double, c_int
import json
import os
import sys


def main():
    if len(sys.argv) < 2:
        print(json.dumps({"error": "Usage: wine_all_channels.py <xrk_file> [dll_path]"}))
        sys.exit(1)

    xrk_path = sys.argv[1]
    if len(sys.argv) >= 3:
        dll_path = sys.argv[2]
    else:
        script_dir = os.path.dirname(os.path.abspath(__file__))
        dll_path = os.path.join(script_dir, "MatLabXRK-2017-64-ReleaseU.dll")

    try:
        dll = ctypes.CDLL(dll_path)
    except Exception as e:
        print(json.dumps({"error": "Failed to load DLL: %s" % e}))
        sys.exit(1)

    dll.open_file.argtypes = [c_char_p]
    dll.open_file.restype = c_int
    dll.close_file_i.argtypes = [c_int]
    dll.close_file_i.restype = None
    dll.get_channels_count.argtypes = [c_int]
    dll.get_channels_count.restype = c_int
    dll.get_channel_name.argtypes = [c_int, c_int]
    dll.get_channel_name.restype = c_char_p
    dll.get_channel_samples_count.argtypes = [c_int, c_int]
    dll.get_channel_samples_count.restype = c_int
    dll.get_channel_samples.argtypes = [c_int, c_int, POINTER(c_double), POINTER(c_double), c_int]
    dll.get_channel_samples.restype = c_int

    # A handle is positive; 0 is a path the DLL could not open.
    idx = dll.open_file(os.path.abspath(xrk_path).encode("utf-8"))
    if idx <= 0:
        print(json.dumps({"error": "Failed to open file: %s" % xrk_path}))
        sys.exit(1)

    try:
        out = {}
        for ch in range(dll.get_channels_count(idx)):
            name_bytes = dll.get_channel_name(idx, ch)
            name = name_bytes.decode("latin-1") if name_bytes else ""
            count = dll.get_channel_samples_count(idx, ch)
            times = (c_double * max(count, 0))()
            values = (c_double * max(count, 0))()
            if count > 0 and dll.get_channel_samples(idx, ch, times, values, count) == 0:
                print(json.dumps({"error": "Failed to get samples of %s" % name}))
                sys.exit(1)
            out[name] = {
                "t_ms": [times[i] * 1000.0 for i in range(max(count, 0))],
                "v": [values[i] for i in range(max(count, 0))],
            }
        print(json.dumps(out))
    finally:
        dll.close_file_i(idx)


if __name__ == "__main__":
    main()
