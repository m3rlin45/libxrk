
# Copyright 2024, Scott Smith.  MIT License (see LICENSE).

from array import array
import concurrent.futures
import ctypes
from dataclasses import dataclass, field
import math
import mmap
import numpy as np
import os
import struct
import sys
import time
import traceback # pylint: disable=unused-import
from typing import Dict, List, Optional
import zlib

import cython
from cython.operator cimport dereference
from libcpp.vector cimport vector

import pyarrow as pa

from . import _aim_xrk_rs
from . import base
from ._aim_xrk_rs import GPS_CHANNEL_NAMES

# 1,2,5,10,20,25,50 Hz
# units
# dec ptr

# Bytes between two progress callbacks. The previous value, 8_000_000, meant no
# callback fired at all for any file under 8 MB — which is most single-session
# logs. 256 KB gives ~20 callbacks on a 5 MB file and ~160 on a 42 MB one, for
# no measurable cost. Keep in step with DEFAULT_PROGRESS_INTERVAL in
# crates/libxrk/src/parser.rs so both backends call back at the same positions.
_PROGRESS_INTERVAL = 262_144

# The parallel path below is only attempted where the platform can start
# threads. Pyodide/WebAssembly cannot: there, passing a progress callback made
# the decode fail with "RuntimeError: can't start new thread" — the same file
# decoded fine without a callback and failed with one. The sequential path
# invokes the callback the same way, so nothing is lost but the parallelism,
# which does not exist on that platform anyway.
_THREADS_AVAILABLE = sys.platform not in ('emscripten', 'wasi')

dc_slots = {'slots': True} if sys.version_info.minor >= 10 else {}

@dataclass(**dc_slots)
class Group:
    index: int
    channels: List[int]
    # The channels entries that have a CHS, in GRP order: a G payload's
    # layout. A GRP may list indices no CHS defines (issue #80); the spec
    # calls this ParseResult.group_members.
    members: List[int] = field(default_factory=list)
    # used during building:
    timecodes: Optional[array] = field(default=None, repr=False)

@dataclass(**dc_slots)
class GroupRef:
    group: Group
    offset: int

@dataclass(**dc_slots)
class Channel:
    index: int = -1
    short_name: str = ""
    long_name: str = ""
    size: int = 0
    units: str = ""
    volts: bool = False  # millivolts with the calibrated flag: divide by 1000
    dec_pts: int = 0
    interpolate: bool = False
    unknown: bytes = b""
    function: str = ""
    source_type: int = 0
    source_channel_id: int = 0
    device_tag: str = ""
    cal_value_1: float = 0.0
    cal_value_2: float = 1.0
    display_range_min: float = 0.0
    display_range_max: float = 0.0
    group: Optional[GroupRef] = None
    timecodes: object = field(default=None, repr=False)
    sampledata: object = field(default=None, repr=False)

@dataclass(**dc_slots)
class Message:
    token: bytes
    num: int
    content: bytes

@dataclass(**dc_slots)
class DataStream:
    """What the parser hands over; GPS processing happens afterwards in _aim_xrk_rs.process_gps()."""
    channels: Dict[str, Channel]
    messages: Dict[str, List[Message]]
    laps: Optional[list]  # (num, start, end, type) rows from LAP messages only; GPS finishes it
    time_offset: Optional[int]
    gps_data: bytes = b""  # raw 56-byte GPS records (GPS/GPS1), file order
    gnfi_data: bytes = b""  # raw 32-byte GNFI records, file order

@dataclass(**dc_slots)
class Decoder:
    stype: str
    interpolate: bool = False
    fixup: object = None

def _nullterm_string(s):
    zero = s.find(0)
    if zero >= 0: s = s[:zero]
    return s.decode('ascii')

_manual_decoders = {
    'Calculated_Gear': Decoder('Q', fixup=lambda a: array('I', [0 if int(x) & 0x80000 else
                                                                (int(x) >> 16) & 7 for x in a])),
    'PreCalcGear':     Decoder('Q', fixup=lambda a: array('I', [0 if int(x) & 0x80000 else
                                                                (int(x) >> 16) & 7 for x in a])),
}

_gear_table = np.arange(65536, dtype=np.uint16)
_gear_table[ord('N')] = 0
_gear_table[ord('1')] = 1
_gear_table[ord('2')] = 2
_gear_table[ord('3')] = 3
_gear_table[ord('4')] = 4
_gear_table[ord('5')] = 5
_gear_table[ord('6')] = 6

_decoders = {
    0:  Decoder('i'), # Master Clock on M4GT4?
    1:  Decoder('H', interpolate=True),  # uint16 integer (e.g. StartRec)
    3:  Decoder('i'), # Master Clock on ScottE46?
    4:  Decoder('h'),
    6:  Decoder('f', interpolate=True),
    8:  Decoder('i'), # iGPS reference
    11: Decoder('h'),
    12: Decoder('i'), # Predictive Time?
    13: Decoder('B'), # status field?
    15: Decoder('H', fixup=lambda a: _gear_table[a]), # ?? NdscSwitch on M4GT4.  Also actual size is 8 bytes
    # float16 samples, returned as float16 (read as 'H' because memoryview
    # only casts to 'e' from Python 3.12). Spec: companion.md section 3.
    20: Decoder('H', interpolate=True,
                fixup=lambda a: np.ndarray(buffer=a, shape=(len(a),), dtype=np.float16)),
    22: Decoder('i'), # Lap Time (variant)
    24: Decoder('i'), # Best Run Diff?
    26: Decoder('i'), # Total Odometer
    27: Decoder('i'), # Reset Odometer
    31: Decoder('i'), # Lap Time
    32: Decoder('i'), # Roll Time
    33: Decoder('i'), # Best Time
    37: Decoder('i'), # GPS_Hours
    38: Decoder('i'), # GPS_Date
    39: Decoder('i'), # GPS_Time
}

# Logger model ID to name mapping
# These values are from the idn message in XRK files
_logger_models = {
    649: "MXP 1.3",
    793: "MXm",
}

# Entries marked DLL are codes no available file carries: the string is what
# the AIM DLL reports for a channel patched to that code, and the decimal
# points are not known (spec/docs/companion.md section 9).
_unit_map = {
    0:  ('', 0), # no unit: an unconfigured input (NONE_0); the AIM DLL reports ''
    1:  ('%', 2),
    2:  ('%/s', 0), # DLL
    3:  ('g', 2),
    4:  ('deg', 1),
    5:  ('deg/s', 1),
    6:  ('#', 0), # number - the AIM DLL reports '#'
    7:  ('Coord', 0), # DLL
    8:  ('m', 0), # Mileage / Distance Lap - RS3 exports as 'm'
    9:  ('Hz', 0),
    10: ('kg/s', 0), # DLL
    11: ('#', 0), # number - the AIM DLL reports '#'
    12: ('mm', 0),
    13: ('kW', 0), # DLL
    14: ('bar', 2),
    15: ('rpm', 0),
    16: ('km/h', 0),
    17: ('C', 1),
    18: ('ms', 0),
    19: ('Nm', 0),
    20: ('km/h', 0),
    21: ('mV', 1),
    22: ('l', 1),
    23: ('l*Lap', 0), # DLL
    24: ('l/s', 0), # ? rs3 displayed 1l/h
    25: ('Date', 0), # DLL
    26: ('time?', 0),
    27: ('A', 0),
    28: ('%', 2), # Luminosity on the official AIM sample; RS3 displays %
    29: ('rpm/s', 0), # DLL
    30: ('lambda', 2),
    31: ('gear', 0),
    32: ('V', 0), # DLL - volts as stored, not divided by 1000 (see Channel.volts)
    33: ('%', 2),
    34: ('l/hkm', 0), # DLL
    35: ('km/l', 0), # DLL
    36: ('ft/s2', 0), # DLL
    37: ('mG', 0), # DLL - MagnetomX/Y/Z on a MyChron 5S
    38: ('krpm', 0), # DLL
    43: ('kg', 3),
}

# Channel function lookup: (maybe_display_format, unit_type_byte) -> function string.
# Derived from RS3 channel properties. See channel_function_observations.md.
# For display_format=0, the function is determined by unit_type_byte (most CAN channels).
# For display_format>0, the function is an AIM-assigned classification.
_function_map = {
    # display_format=0: generic CAN/ECU channels, function determined by unit_type_byte
    (0, 0x01): 'Percent',
    (0, 0x03): 'Acceleration',
    (0, 0x04): 'Angle',
    (0, 0x05): 'Angular Rate',
    (0, 0x0b): 'Number',
    (0, 0x0c): 'Distance',
    (0, 0x0e): 'Pressure',
    (0, 0x0f): 'Engine RPM',
    (0, 0x10): 'Rear Wheel Speed',
    (0, 0x11): 'Temperature',           # default for (0, 0x11); see _function_map_override
    (0, 0x12): 'Time',
    (0, 0x15): 'Voltage',
    (0, 0x91): 'Exhaust Temperature',
    (0, 0x9a): 'Lap Time',
    # display_format>0: AIM-assigned function categories
    (1, 0x95): 'Battery Voltage',
    (2, 0x9a): 'Total Odometer',
    (3, 0x1a): 'Reset Odometer',
    (5, 0x1a): 'Best Lap Time',
    (5, 0x9a): 'Rolling Lap Time',
    (6, 0x06): 'Gear',
    (6, 0x1f): 'Gear',
    (9, 0x1e): 'Lambda',
    (11, 0x91): 'Oil Temperature',
    (13, 0x84): 'Steering Angle',
    (14, 0x81): 'Percentage Throttle Load',
    (16, 0x91): 'Water Temperature',
    (17, 0x03): 'Inline Acceleration',
    (17, 0x05): 'Roll Rate',
    (17, 0x83): 'Lateral Acceleration',
    (17, 0x85): 'Pitch Rate',
    (18, 0x03): 'Vertical Acceleration',
    (18, 0x05): 'Yaw Rate',
    (21, 0x12): 'Master Clock',
    (26, 0x21): 'Device Brightness',
    (27, 0x92): 'Best Run Diff',
    (28, 0x12): 'Prev Lap Diff',
    (28, 0x92): 'Ref Lap Diff',
    (35, 0x92): 'Best Today Diff',
    (128, 0x10): 'Vehicle Speed',
    (128, 0x91): 'Intake Air Temperature',
    (128, 0x9a): 'Lap Time',
    (129, 0x9a): 'GPS Time',
    (130, 0x0e): 'Brake Circuit Pressure',
    (144, 0x91): 'Water Temperature',
    (145, 0x03): 'Inline Acceleration',
    (145, 0x83): 'Lateral Acceleration',
    (146, 0x05): 'Yaw Rate',
    (169, 0x8c): 'LF Shock Position',
}

# Override for (display_format=0, unit_type=0x11) when config_flags disambiguates:
# config_flags=1 -> Device Temperature (internal logger sensor)
_function_map_override = {
    (0, 0x11, 1): 'Device Temperature',
}

def _resolve_function(display_format, unit_type_byte, config_flags):
    """Resolve the channel function string from CHS fields.

    Uses (display_format, unit_type_byte) as the primary lookup key,
    with config_flags as a tiebreaker for ambiguous cases.
    Returns empty string for unknown combinations.
    """
    override = _function_map_override.get((display_format, unit_type_byte, config_flags))
    if override is not None:
        return override
    return _function_map.get((display_format, unit_type_byte), '')

def _ndarray_from_mv(mv):
    mv = memoryview(mv) # force it
    return np.ndarray(buffer=mv, shape=(len(mv),), dtype=np.dtype(mv.format))

def _sliding_ndarray(buf, typ):
    return np.ndarray(buffer=buf, dtype=typ,
                      shape=(len(buf) - array(typ).itemsize + 1,), strides=(1,))

def _tokdec(s):
    if s: return ord(s[0]) + 256 * _tokdec(s[1:])
    return 0

def _tokenc(i):
    s = ''
    while i:
        s += chr(i & 255)
        i >>= 8
    return s

accum = cython.struct(
    last_timecode=cython.int,
    add_helper=cython.ushort,
    Mms=cython.uint,
    data=vector[cython.uchar],
    timecodes=vector[cython.int])

cdef packed struct smsg_hdr:  # covers G, S, and M messages
    cython.ushort op
    cython.int timecode
    cython.ushort index
    cython.ushort count # for M messages only
    # data field(s) follow(s), size depends on type/group

cdef packed struct cmsg_hdr:  # covers c messages
    cython.ushort op
    cython.uchar unk1 # always 0?
    cython.ushort channel # bottom 3 bits always 4?
    cython.uchar unk3 # always 0x84?
    cython.uchar unk4 # always 6?
    cython.int timecode
    # data field follows, size depends on type

cdef packed struct hmsg_hdr:
    cython.ushort op
    cython.uint tok
    cython.int hlen
    cython.uchar ver
    cython.uchar cl

cdef packed struct hmsg_ftr:
    cython.uchar op
    cython.uint tok
    cython.ushort bytesum
    cython.uchar cl

cdef union msg_hdr:
    smsg_hdr s
    cmsg_hdr c
    hmsg_hdr h

ctypedef const cython.uchar* byte_ptr
ctypedef vector[accum] vaccum

cdef extern from '<numeric>' namespace 'std' nogil:
    T accumulate[InputIt, T](InputIt first, InputIt last, T init)

cdef _resize_vaccum(vaccum & v, size_t idx):
    if idx >= v.size():
        old_len = v.size()
        v.resize(idx + 1)
        for i in range(old_len, v.size()):
            v[i].last_timecode = -1
            v[i].add_helper = 1
            v[i].Mms = 0


cdef class _SampleAccumulators:
    """Owns the raw per-message sample buffers for one decode.

    gc_data[0]: G messages (groups), [1]: S messages, [2]: c messages
    (expansion channels), [3]: M messages.

    A C++ attribute of a cdef class is constructed in tp_new and destroyed in
    tp_dealloc, so the buffers are freed as soon as the last reference drops,
    on normal return or exception. Nothing references this object back, so it
    never waits on the cyclic GC, and the numpy arrays built from it are all
    copies, so nothing outlives it pointing into its memory (issue #111: a
    C array of these vectors captured by a closure was never destroyed).
    """
    cdef vector[vaccum] gc_data
    cdef list channels
    cdef object time_offset

    def __cinit__(self):
        self.gc_data.resize(4)

    def process_group(self, g):
        cdef accum * data_p
        g.timecodes = np.array([], dtype=np.int32).data
        if g.index < self.gc_data[0].size():
            data_p = &self.gc_data[0][g.index]
            if data_p.data.size():
                # Borrowed view; the subtraction below yields an owned array.
                samples = np.asarray(<cython.uchar[:data_p.data.size()]> &data_p.data[0])
                rows = len(samples) // (data_p.add_helper - 3)
                g.timecodes = np.ndarray(buffer=samples, dtype=np.int32,
                                         shape=(rows,),
                                         strides=(data_p.add_helper-3,)) - self.time_offset
        for ch in g.members:
            self.process_channel(self.channels[ch])

    def process_channel(self, c):
        cdef accum * data_p
        if c.long_name in _manual_decoders:
            d = _manual_decoders[c.long_name]
        elif c.unknown[20] in _decoders:
            d = _decoders[c.unknown[20]]
        else:
            return

        c.interpolate = d.interpolate
        # A GRP only says how a G message would be laid out. A logger may
        # declare one and never send a G message, writing each member's
        # samples as S messages instead (MyChron 5S, issue #80), so a member
        # of a group with no G rows is read like any other channel.
        grp = c.group.group if c.group else None
        if (grp is not None and grp.index < self.gc_data[0].size()
                and self.gc_data[0][grp.index].data.size()):
            c.timecodes = grp.timecodes
            data_p = &self.gc_data[0][grp.index]
            # TREAD LIGHTLY - borrowed view into data_p.data, copied out below
            view = np.asarray(<cython.uchar[:data_p.data.size()]> &data_p.data[0])
            c.sampledata = np.ndarray(buffer=view[c.group.offset:], dtype=d.stype,
                                      shape=grp.timecodes.shape,
                                      strides=(data_p.add_helper-3,)).copy()
        else:
            # check for S messages
            view_offset = 6
            stride_offset = 3
            data_p = &self.gc_data[1][c.index]
            if not data_p.data.size():
                # No? maybe c messages
                view_offset = 4
                stride_offset = 8
                data_p = &self.gc_data[2][c.index]
            if data_p.data.size():
                if len(c.timecodes) != 0:
                    raise ValueError("Can't have both S/c and M records for channel %s (index=%d, %d vs %d)" % (c.long_name, c.index, len(c.timecodes), data_p.data.size()))

                # TREAD LIGHTLY - raw pointers here
                view = np.asarray(<cython.uchar[:data_p.data.size()]> &data_p.data[0])
                rows = len(view) // (data_p.add_helper - stride_offset)

                tc = np.ndarray(buffer=view, dtype=np.int32,
                                shape=(rows,), strides=(data_p.add_helper-stride_offset,)).copy()
                samp = np.ndarray(buffer=view[view_offset:], dtype=d.stype,
                                  shape=(rows,), strides=(data_p.add_helper-stride_offset,)).copy()
            else:
                data_p = &self.gc_data[3][c.index] # M messages
                if data_p.timecodes.size():
                    tc = np.asarray(<cython.int[:data_p.timecodes.size()]>
                                    &data_p.timecodes[0]).copy()
                    samp = np.ndarray(buffer=np.asarray(<cython.uchar[:data_p.data.size()]>
                                                        &data_p.data[0]),
                                      dtype=d.stype, shape=tc.shape).copy()
                else:
                    tc = _ndarray_from_mv(c.timecodes)
                    samp = _ndarray_from_mv(memoryview(c.sampledata).cast(d.stype))
            c.timecodes = (tc - self.time_offset).data
            c.sampledata = samp.data

        if d.fixup:
            c.sampledata = memoryview(d.fixup(c.sampledata))
        if c.volts: # unit_type 21 is mV; calibrated flag converts to V
            _mv = np.asarray(c.sampledata)
            if _mv.dtype == np.float16:
                # Volts are float32: the quotient is not a float16 (11264 mV
                # is one, 11.264 V is not), so widen before dividing.
                _mv = _mv.astype(np.float32)
            c.sampledata = np.divide(_mv, 1000).data
        # Loggers write IEEE infinities into float channels as "no value"
        # sentinels (fp16 0x7C00 on an unconnected External Voltage, fp32
        # 0xFF800000 on CAN channels during dropouts). The AIM DLL returns
        # 0.0 for those; libxrk reports NaN so they read as missing. See
        # spec/docs/companion.md section 3 ("Non-finite samples").
        if memoryview(c.sampledata).format in ('e', 'f', 'd'):
            _vals = np.asarray(c.sampledata)
            _finite = np.isfinite(_vals)
            if not _finite.all():
                _vals = _vals.copy()
                _vals[~_finite] = np.nan
                c.sampledata = _vals.data


def _expansion_channel_index(channel_field, channels):
    """The CHS channel a V2/V3 (c) message's channel_field carries, or -1.

    spec/xrk_format.py:expansion_channel_index (issue #195): the field
    encodes the CHS index as (channel_field & 0x0FFF) >> 3 and resolves to
    it if a CHS with that index exists; there is no other condition. Each
    field resolves on its own, so an unresolved field never moves another
    onto a different channel.
    """
    index = (channel_field & 0x0FFF) >> 3
    if index < len(channels) and channels[index] is not None:
        return index
    return -1


# Spacing of a cycle's V2/V3 samples in ms.
_EXPANSION_STEP_MS = 2


def _expansion_samples(is_v2, payload, width):
    """The samples of a V2/V3 payload in time order.

    spec/xrk_format.py:expansion_samples: width-byte slots s0, s1, ...
    (4 // width of them in a V2, 2 // width in a V3); a V2's first sample
    is its newest (s1 .. s(n-1), s0), a V3's are in payload order.
    """
    count = len(payload) // width if width > 0 else 0
    samples = [payload[k * width:(k + 1) * width] for k in range(count)]
    if is_v2:
        samples = samples[1:] + samples[:1]
    return samples


def _expansion_slots(is_v2, base_side, width):
    """(offsets in ms, priority) of a V2/V3 message's samples in time order.

    spec/xrk_format.py:expansion_sample_slots. For 2-byte samples: +4 side
    s1 @ tc-4, s0 @ tc-2 (priority 1); base side s1 @ tc-4, s0 @ tc
    (priority 3); V3 one sample at its anchor (priority 2).
    """
    step = _EXPANSION_STEP_MS
    n = 4 // width if width > 0 else 0
    m = 2 // width if width > 0 else 0
    if not is_v2:
        return [j * step for j in range(m)], 2
    first = -2 * step
    if not base_side:
        return [first + j * step for j in range(n)], 1
    if n == 0:
        return [], 3
    return [first + j * step for j in range(n - 1)] + [first + (n - 1 + m) * step], 3


def _expansion_v3_anchor(anchor_tc, base_anchor, width):
    """The time of a V3's first sample (spec/xrk_format.py:expansion_v3_anchor)."""
    step = _EXPANSION_STEP_MS
    n = 4 // width if width > 0 else 0
    return anchor_tc + (n - 1) * step - (2 * step if base_anchor else 0)


@cython.wraparound(False)
def _decode_sequence(s, progress=None):
    cdef const cython.uchar[::1] sv = s
    groups = []
    channels = []
    messages = {}
    tok_GPS: cython.uint = _tokdec('GPS')
    tok_GPS1: cython.uint = _tokdec('GPS1')
    tok_GNFI: cython.uint = _tokdec('GNFI')
    progress_interval: cython.Py_ssize_t = _PROGRESS_INTERVAL
    next_progress: cython.Py_ssize_t = progress_interval
    pos: cython.Py_ssize_t = 0
    oldpos: cython.Py_ssize_t = pos
    badbytes: cython.Py_ssize_t = 0
    badpos: cython.Py_ssize_t = 0
    ord_op: cython.int = ord('(')
    ord_cp: cython.int = ord(')')
    ord_op_G : cython.int = ord_op + 256 * ord('G')
    ord_op_S : cython.int = ord_op + 256 * ord('S')
    ord_op_M : cython.int = ord_op + 256 * ord('M')
    ord_op_c : cython.int = ord_op + 256 * ord('c')
    ord_lt: cython.int = ord('<')
    ord_lt_h : cython.int = ord_lt + 256 * ord('h')
    ord_gt: cython.int = ord('>')
    len_s: cython.Py_ssize_t = len(s)
    cdef _SampleAccumulators acc = _SampleAccumulators()
    time_offset = None
    t1 = time.perf_counter()
    cdef vaccum * data_cat
    cdef accum * data_p
    cdef cython.int * tc_ptr
    gpsmsg: vector[cython.uchar]
    gnfimsg: vector[cython.uchar]
    show_all: cython.int = 0
    show_bad: cython.int = 0
    # Buffers for V2/V3 (c)-message variants — see spec/docs/unknown_regions.md
    # and spec/xrk_format.py:_resolve_c_variants. Channel_index resolution for
    # these variants happens after the main loop (_expansion_channel_index needs
    # the final CHS table, and which fields pair up is only known once every
    # field has been seen). Buffer per ch_field, resolve after the main loop.
    # Structure: ch_field -> list[(is_v2, base, tc, payload)] in file order;
    #   V2: base = base-side field, tc = the message's; V3: base = timed from
    #   a base V2, tc = that V2's. Placed by _expansion_slots after the loop:
    #   priority 3 = V2(base), 2 = V3, 1 = V2(+4); higher wins on tc collision.
    v2v3_by_cf = {}
    # For V3 timecode synthesis — track most recent V2(base) and V2(+4) tc
    # per pair (keyed by base_cf and plus4_cf respectively) plus file-order
    # position to pick the more-recent anchor per _resolve_c_variants' rule.
    last_v2_base_tc = {}   # base_cf -> (tc, file_pos)
    last_v2_plus4_tc = {}  # plus4_cf -> (tc, file_pos)
    c_var_pos: cython.int = 0
    while pos < len_s:
        try:
            while True:
                oldpos = pos
                if pos + 10 >= len_s: # smallest message is 3 (frame) + 4 (tc) + 2 (idx) + 1 (data)
                    raise IndexError
                msg = <msg_hdr *>&sv[pos]
                typ: cython.int = msg.s.op
                if abs(typ - (ord_op_G + ord_op_S) // 2) == (ord_op_S - ord_op_G) // 2:
                    data_cat = &acc.gc_data[typ == ord_op_S]
                    data_p = &dereference(data_cat)[msg.s.index]
                    if data_p >= &dereference(data_cat.end()):
                        raise IndexError
                    pos += data_p.add_helper
                    last = &sv[pos-1]
                    if last[0] != ord_cp:
                        raise ValueError("%s at %x" % (chr(s[pos-1]), pos-1))
                    if show_all:
                        print('tc=%d %s idx=%d' % (msg.s.timecode, chr(msg.s.op >> 8), msg.s.index))
                    if msg.s.timecode > data_p.last_timecode:
                        data_p.last_timecode = msg.s.timecode
                        data_p.data.insert(data_p.data.end(),
                                           <const cython.uchar *>&msg.s.timecode, last)
                elif typ == ord_op_M:
                    data_p = &acc.gc_data[3][msg.s.index]
                    if data_p >= &dereference(acc.gc_data[3].end()):
                        raise IndexError
                    if data_p.Mms == 0:
                        raise ValueError('No ms understood for channel %s' %
                                         channels[msg.s.index].long_name)
                    pos += data_p.add_helper * msg.s.count + 10
                    if sv[pos] != ord_cp:
                        raise ValueError("%s at %x" % (chr(s[pos]), pos))
                    if show_all:
                        print('tc=%d M idx=%d cnt=%d ms=%d' %
                              (msg.s.timecode, msg.s.index, msg.s.count, data_p.Mms))
                    # Compute how many samples to skip (overlap with already-accepted data)
                    m_skip: cython.int = 0
                    if msg.s.timecode <= data_p.last_timecode and data_p.Mms > 0:
                        m_skip = (data_p.last_timecode - msg.s.timecode) // data_p.Mms + 1
                    if m_skip < msg.s.count:
                        data_p.last_timecode = msg.s.timecode + (msg.s.count-1) * data_p.Mms
                        m_tc : cython.int
                        for m_tc in range(m_skip, msg.s.count):
                            data_p.timecodes.push_back(msg.s.timecode + m_tc * data_p.Mms)
                        data_p.data.insert(data_p.data.end(),
                                           &sv[oldpos+10 + m_skip * data_p.add_helper],
                                           &sv[pos])
                    pos += 1
                elif typ == ord_op_c:
                    if msg.c.unk3 != 0x84:
                        raise ValueError('Unexpected c.unk3: %x' % msg.c.unk3)
                    if msg.c.unk1 == 0 and msg.c.unk4 == 6:
                        # V1 — existing format, channel_index = channel_field >> 3
                        if (msg.c.channel & 7) != 4:
                            raise ValueError('Unexpected c.channel low bits: %x' % (msg.c.channel & 7))
                        data_cat = &acc.gc_data[2]
                        data_p = &dereference(data_cat)[msg.c.channel >> 3]
                        if data_p >= &dereference(data_cat.end()):
                            raise IndexError
                        pos += data_p.add_helper
                        last = &sv[pos-1]
                        if last[0] != ord_cp:
                            raise ValueError("%s at %x" % (chr(s[pos-1]), pos-1))
                        if show_all:
                            print('tc=%d c idx=%d' % (msg.c.timecode, msg.c.channel >> 3))
                        if msg.c.timecode > data_p.last_timecode:
                            data_p.last_timecode = msg.c.timecode
                            data_p.data.insert(data_p.data.end(),
                                               <const cython.uchar *>&msg.c.timecode, last)
                    elif msg.c.unk1 == 0 and msg.c.unk4 == 8:
                        # V2 long — 16 bytes, a 4-byte payload, placed once
                        # its channel's sample size is known (_expansion_slots).
                        # See spec/docs/unknown_regions.md for the derivation.
                        if pos + 16 > len_s:
                            raise IndexError
                        if sv[pos+15] != ord_cp:
                            raise ValueError("V2 close: %s at %x" % (chr(s[pos+15]), pos+15))
                        cf = msg.c.channel
                        tc = msg.c.timecode
                        low = cf & 0xF
                        base_side = low == 0 or low == 8
                        v2v3_by_cf.setdefault(cf, []).append(
                            (True, base_side, tc, bytes(s[pos+11:pos+15]))
                        )
                        if base_side:
                            last_v2_base_tc[cf] = (tc, c_var_pos)
                        else:
                            last_v2_plus4_tc[cf] = (tc, c_var_pos)
                        c_var_pos += 1
                        pos += 16
                    elif msg.c.unk1 == 1 and msg.c.unk4 == 2:
                        # V3 short — 10 bytes, a 2-byte payload, timed from
                        # the most recent V2 on the same pair in file order
                        # (_expansion_v3_anchor, once the sample size is known).
                        if pos + 10 > len_s:
                            raise IndexError
                        if sv[pos+9] != ord_cp:
                            raise ValueError("V3 close: %s at %x" % (chr(s[pos+9]), pos+9))
                        cf = msg.c.channel
                        b = bytes(s[pos+7:pos+9])
                        base_cf = cf ^ 0x4
                        base_entry = last_v2_base_tc.get(base_cf)
                        plus4_entry = last_v2_plus4_tc.get(cf)
                        if base_entry is not None and (
                            plus4_entry is None or base_entry[1] >= plus4_entry[1]
                        ):
                            v2v3_by_cf.setdefault(cf, []).append((False, True, base_entry[0], b))
                        elif plus4_entry is not None:
                            v2v3_by_cf.setdefault(cf, []).append((False, False, plus4_entry[0], b))
                        c_var_pos += 1
                        pos += 10
                    else:
                        raise ValueError(
                            'Unknown c variant: unk1=%x unk4=%x' %
                            (msg.c.unk1, msg.c.unk4)
                        )
                elif typ == ord_lt_h:
                    if pos > next_progress:
                        next_progress += progress_interval
                        if progress:
                            progress(pos, len(s))
                    tok: cython.uint = msg.h.tok
                    hlen: cython.Py_ssize_t = msg.h.hlen
                    if hlen >= len_s:
                        raise IndexError
                    ver = msg.h.ver
                    if msg.h.cl != ord_gt:
                        raise ValueError("Expected '>' at %x, got %s" % (pos+11, chr(msg.h.cl)))
                    pos += 12

                    # get some "free" range checking here before we go walking data[]
                    if sv[pos+hlen] != ord_lt:
                        raise ValueError("Expected '<' at %x, got %s" % (pos+hlen, s[pos+hlen]))

                    bytesum: cython.ushort = accumulate[byte_ptr, cython.int](
                        &sv[pos], &sv[pos+hlen], 0)
                    pos += hlen

                    msgf = <hmsg_ftr *>&sv[pos]

                    if msgf.tok != tok:
                        raise ValueError("Token mismatch: %x vs %x at %x" % (msgf.tok, tok, pos+1))
                    if msgf.bytesum != bytesum:
                        raise ValueError('Checksum mismatch: %x vs %x at %x' % (msgf.bytesum, bytesum, pos+5))
                    if msgf.cl != ord_gt:
                        raise ValueError("Expected '>' at %x, got %s" % (pos+7, chr(msgf.cl)))
                    pos += 8

                    if (tok >> 24) == 32:
                        tok -= 32 << 24 # rstrip(' ')

                    if tok == tok_GPS or tok == tok_GPS1:
                        # fast path common case
                        gpsmsg.insert(gpsmsg.end(), &sv[oldpos+12], &sv[pos-8])
                    elif tok == tok_GNFI:
                        # fast path for GNFI messages (logger internal clock)
                        gnfimsg.insert(gnfimsg.end(), &sv[oldpos+12], &sv[pos-8])
                    else:
                        data = s[oldpos + 12 : pos - 8]
                        if tok == _tokdec('CNF'):
                            # Reset last_timecode so data from new CNF sections
                            # is not dropped by the dedup check (timecodes may
                            # restart or overlap across CNF boundaries).
                            for cat_idx in range(4):
                                for acc_idx in range(acc.gc_data[cat_idx].size()):
                                    acc.gc_data[cat_idx][acc_idx].last_timecode = -1
                            data = _decode_sequence(data).messages
                            #channels = {} # Replays don't necessarily contain all the original channels
                            for m in data[_tokdec('CHS')]:
                                channels += [None] * (m.content.index - len(channels) + 1)
                                if not channels[m.content.index]:
                                    channels[m.content.index] = m.content
                                    _resize_vaccum(acc.gc_data[1], m.content.index)
                                    acc.gc_data[1][m.content.index].add_helper = m.content.size + 9
                                    _resize_vaccum(acc.gc_data[2], m.content.index)
                                    acc.gc_data[2][m.content.index].add_helper = m.content.size + 12
                                    _resize_vaccum(acc.gc_data[3], m.content.index)
                                    acc.gc_data[3][m.content.index].add_helper = m.content.size
                                    acc.gc_data[3][m.content.index].Mms = struct.unpack_from(
                                        '<I', m.content.unknown, 64)[0] // 1000
                                else:
                                    # A later CNF re-definition reflects the logger's
                                    # current configuration: the last write wins on
                                    # names. The AIM official sample renames
                                    # "Temperature 1" -> "Exhaust Temp" in its final
                                    # CNF, and the official DLL exposes the new name
                                    # carrying the full data stream. Other CHS fields
                                    # and the accumulator layout are assumed stable
                                    # across re-definitions. Matches the spec's
                                    # _merge_cnf_result and the Rust backend.
                                    channels[m.content.index].short_name = m.content.short_name
                                    channels[m.content.index].long_name = m.content.long_name
                            for m in data.get(_tokdec('GRP'), []):
                                groups += [None] * (m.content.index - len(groups) + 1)
                                groups[m.content.index] = m.content
                                # Members without a CHS contribute no bytes
                                # to a G payload, as in the spec's
                                # _register_grp and the Rust backend. A
                                # MyChron 5S lists members 16..3960 with 72
                                # channels defined (issue #80); indexing
                                # channels[] with those raised here and
                                # discarded the whole CNF.
                                m.content.members = [
                                    ch for ch in m.content.channels
                                    if ch < len(channels) and channels[ch]]
                                idx = 6
                                for ch in m.content.members:
                                    channels[ch].group = GroupRef(m.content, idx)
                                    idx += channels[ch].size
                                if show_all:
                                    print('GROUP', m.content.index,
                                          [(ch, channels[ch].long_name, channels[ch].size)
                                           for ch in m.content.members])

                                _resize_vaccum(acc.gc_data[0], m.content.index)
                                acc.gc_data[0][m.content.index].add_helper = 3 + idx
                        elif tok == _tokdec('GRP'):
                            data = memoryview(data).cast('H')
                            if data[1] != len(data[2:]):
                                raise ValueError("GRP channel count mismatch: %d vs %d" % (data[1], len(data[2:])))
                            data = Group(index = data[0], channels = data[2:])
                        elif tok == _tokdec('CDE'):
                            data = ['%02x' % x for x in data]
                        elif tok == _tokdec('CHS'):
                            dcopy = bytearray(data) # copy
                            data = Channel()
                            (data.index,
                             data.short_name,
                             data.long_name,
                             data.size) = struct.unpack('<H22x8s24s16xB39x', dcopy)
                            try:
                                data.units, data.dec_pts = _unit_map[dcopy[12] & 127]
                            except KeyError:
                                print('Unknown units[%d] for %s' %
                                      (dcopy[12] & 127, _nullterm_string(data.long_name)))
                                data.units = ''
                                data.dec_pts = 0
                            if dcopy[12] == 0x80 | 21:
                                # mV with the calibrated flag. Keyed on the
                                # byte, not on units == 'V': code 32 is 'V'
                                # too and is not divided.
                                data.units = 'V'
                                data.volts = True

                            # CHS layout (112 bytes):
                            # [0:2]    uint16 LE   channel index
                            # [2:4]    padding
                            # [4:6]    uint16 LE   hardware ID (non-zero for GPS only)
                            # [6:8]    uint16 LE   source channel ID within device
                            # [8:12]   uint32 LE   hardware reference (GPS-only)
                            # [12]     uint8       unit type (lower 7 bits); high bit = calibrated flag
                            # [13]     uint8       maybe_display_format (function lookup key; see _function_map)
                            # [14:16]  uint16 LE   maybe_config_flags (function tiebreaker for byte 13=0)
                            # [16]     uint8       source type (1=internal, 5=GPS, 9=CAN, etc.)
                            # [17:20]  padding
                            # [20]     uint8       decoder type, used by _decoders
                            # [21:24]  padding
                            # [24:32]  char[8]     short name
                            # [32:56]  char[24]    long name
                            # [56:64]  padding
                            # [64:68]  uint32 LE   sample period in microseconds; Mms = value // 1000
                            # [68:70]  uint16 LE   data offset into packed channel data
                            # [70:72]  padding
                            # [72]     uint8       data size (bytes per sample)
                            # [73:76]  padding
                            # [76:80]  char[4]     device tag ("@AIM" or null)
                            # [80]     uint8       device node ID
                            # [81]     uint8       maybe_device_flags (3 values: 0x00, 0x02, 0x10)
                            # [82:84]  unknown (non-zero on external GPS, hw_id=2018)
                            # [84]     uint8       maybe_output_type (1/4/6/0xFF)
                            # [85:88]  padding
                            # [88:92]  uint32 LE   display index (0xFFFFFFFF for virtual)
                            # [92]     uint8       maybe_output_size (0/2/4/8)
                            # [93:96]  padding
                            # [96:100] float32 LE  cal_value_1 (= CAL offset 24; confirmed)
                            # [100:104] float32 LE cal_value_2 (= CAL offset 28; confirmed)
                            # [104:108] float32 LE display range min
                            # [108:112] float32 LE display range max

                            # Validate padding bytes - if any are non-zero, this CHS
                            # layout has unknown fields we haven't seen before.
                            _chs_padding = (
                                dcopy[2:4] + dcopy[17:20] + dcopy[21:24] +
                                dcopy[56:64] + dcopy[70:72] + dcopy[73:76] +
                                dcopy[85:88] + dcopy[93:96]
                            )
                            if any(_chs_padding):
                                _ch_name = dcopy[32:56].split(b'\x00')[0].decode(
                                    'ascii', errors='replace')
                                _nonzero = [
                                    (i, b) for i, b in enumerate(dcopy)
                                    if b != 0 and i in (
                                        2, 3, 17, 18, 19, 21, 22, 23,
                                        56, 57, 58, 59, 60, 61, 62, 63,
                                        70, 71, 73, 74, 75,
                                        85, 86, 87, 93, 94, 95)
                                ]
                                print(
                                    'CHS padding non-zero for channel %s: %s. '
                                    'Please report at '
                                    'https://github.com/m3rlin45/libxrk/issues '
                                    'with your XRK file.' %
                                    (_ch_name,
                                     ', '.join('[%d]=0x%02x' % (i, b)
                                               for i, b in _nonzero)))

                            data.source_type = dcopy[16]
                            data.source_channel_id = struct.unpack_from('<H', dcopy, 6)[0]
                            _dtag = dcopy[76:80]
                            data.device_tag = _dtag.rstrip(b'\x00').decode('ascii', errors='replace') if any(_dtag) else ''
                            (data.cal_value_1, data.cal_value_2,
                             data.display_range_min, data.display_range_max
                            ) = struct.unpack_from('<4f', dcopy, 96)
                            data.function = _resolve_function(
                                dcopy[13],  # maybe_display_format
                                dcopy[12],  # unit_type_byte
                                struct.unpack_from('<H', dcopy, 14)[0],  # maybe_config_flags
                            )

                            dcopy[0:2] = [0] * 2 # reset index
                            dcopy[24:32] = [0] * 8 # short name
                            dcopy[32:56] = [0] * 24 # long name
                            data.unknown = bytes(dcopy)
                            data.short_name = _nullterm_string(data.short_name)
                            data.long_name = _nullterm_string(data.long_name)
                            data.timecodes = array('i')
                            data.sampledata = bytearray()
                        elif tok == _tokdec('LAP'):
                            # cache first time offset for use later
                            # v0/v1: 20-byte payload, absolute end time at [16:20].
                            # v2: 32-byte payload, absolute end time at [28:32]
                            # ([16:20] tracks the duration instead). See
                            # spec/docs/unknown_regions.md ("LAP version 2").
                            if len(data) >= 32:
                                duration, end_time = struct.unpack_from('<4xI20xI', data, 0)
                            else:
                                duration, end_time = struct.unpack('<4xI8xI', data)
                            if time_offset is None:
                                time_offset = end_time - duration
                        elif tok in (_tokdec('RCR'), _tokdec('VEH'), _tokdec('CMP'), _tokdec('VTY'), _tokdec('NDV'), _tokdec('TMD'), _tokdec('TMT'),
                                     _tokdec('DBUN'), _tokdec('DBUT'), _tokdec('DVER'), _tokdec('MANL'), _tokdec('MODL'), _tokdec('MANI'),
                                     _tokdec('MODI'), _tokdec('HWNF'), _tokdec('PDLT'), _tokdec('NTE'),
                                     _tokdec('+LM'), _tokdec('MAN'), _tokdec('MOD')):
                            data = _nullterm_string(data)
                        elif tok == _tokdec('idn'):
                            # idn message: 56-byte payload with logger info
                            # Offset +0: model ID (16-bit LE)
                            # Offset +6: logger ID (32-bit LE)
                            if len(data) >= 10:
                                model_id = struct.unpack('<H', data[0:2])[0]
                                logger_id = struct.unpack('<I', data[6:10])[0]
                                data = {'model_id': model_id, 'logger_id': logger_id}
                        elif tok == _tokdec('SRC'):
                            # SRC message contains embedded idn data
                            # Format: 3-byte token + 1-byte version + 2-byte length + payload
                            if len(data) >= 62 and data[:3] == b'idn':
                                # Parse the embedded idn payload (skip 6-byte header)
                                idn_payload = data[6:62]
                                model_id = struct.unpack('<H', idn_payload[0:2])[0]
                                logger_id = struct.unpack('<I', idn_payload[6:10])[0]
                                # Store as idn message type for metadata extraction
                                idn_msg = Message(_tokdec('idn'), 1, {'model_id': model_id, 'logger_id': logger_id})
                                if _tokdec('idn') not in messages:
                                    messages[_tokdec('idn')] = []
                                messages[_tokdec('idn')].append(idn_msg)
                        elif tok == _tokdec('GPSR'):
                            if len(data) >= 36:
                                gps_type = _nullterm_string(data[4:8])
                                gps_channel_idx = struct.unpack_from('<H', data, 22)[0]
                                # [32:36] unknown; 410 in most files, other values seen.
                                # Parsed and carried, not interpreted. See
                                # spec/docs/unknown_regions.md.
                                gps_u32_32 = struct.unpack_from('<I', data, 32)[0]
                                data = {'type': gps_type,
                                        'channel_index': gps_channel_idx,
                                        'u32_32': gps_u32_32}
                        elif tok == _tokdec('RACM'):
                            if len(data) > 1:
                                data = _nullterm_string(data)
                            else:
                                data = data[0]
                                if data != 0:
                                    print('libxrk: unexpected RACM flag %d (expected 0).'
                                          ' Please report at https://github.com/m3rlin45/libxrk/issues'
                                          % data)
                        elif tok == _tokdec('VET'):
                            if len(data) > 1:
                                data = _nullterm_string(data)
                            else:
                                data = data[0]
                        elif tok == _tokdec('iSLV'):
                            if len(data) >= 16 and data[:3] == b'idn':
                                idn = data[6:]
                                if len(idn) >= 10:
                                    model_id = struct.unpack('<H', idn[0:2])[0]
                                    logger_id = struct.unpack('<I', idn[6:10])[0]
                                    data = {'model_id': model_id, 'logger_id': logger_id}
                        elif tok == _tokdec('CAL'):
                            if len(data) >= 40:
                                _cal_u32_8 = struct.unpack_from('<I', data, 8)[0]
                                if _cal_u32_8 != 1:
                                    print('libxrk: unexpected CAL u32[8]=%d (expected 1).'
                                          ' Please report at https://github.com/m3rlin45/libxrk/issues'
                                          % _cal_u32_8)
                                cal_type = struct.unpack_from('<I', data, 20)[0]
                                if cal_type not in (1, 20):
                                    print('libxrk: unexpected CAL type %d (expected 1 or 20).'
                                          ' Please report at https://github.com/m3rlin45/libxrk/issues'
                                          % cal_type)
                                val_1 = struct.unpack_from('<f', data, 24)[0]
                                val_2 = struct.unpack_from('<f', data, 28)[0]
                                cal = {'type': cal_type, 'raw_1': val_1, 'raw_2': val_2}
                                if cal_type == 1 and len(data) >= 40:
                                    cal['output_1'] = struct.unpack_from('<f', data, 32)[0]
                                    cal['output_2'] = struct.unpack_from('<f', data, 36)[0]
                                data = cal
                        elif tok == _tokdec('ENF'):
                            data = _decode_sequence(data).messages
                        elif tok == _tokdec('TRK'):
                            data = {'name': _nullterm_string(data[:32]),
                                    'sf_lat': memoryview(data).cast('i')[9] / 1e7,
                                    'sf_long': memoryview(data).cast('i')[10] / 1e7}
                        elif tok == _tokdec('ODO'):
                            # not sure how to map fuel.
                            # Fuel Used channel claims 8.56l used (2046.0-2037.4)
                            # Fuel Used odo says 70689.
                            data = {_nullterm_string(data[i:i+16]):
                                    {'time': memoryview(data[i+16:i+24]).cast('I')[0], # seconds
                                     'dist': memoryview(data[i+16:i+24]).cast('I')[1]} # meters
                                    for i in range(0, len(data), 64)
                                    # not sure how to parse fuel, doesn't match any expected units
                                    if not _nullterm_string(data[i:i+16]).startswith('Fuel')}

                        try:
                            messages[tok].append(Message(tok, ver, data))
                        except KeyError:
                            messages[tok] = [Message(tok, ver, data)]
                else:
                    raise ValueError("Unknown byte sequence %02x%02x at %x" % (s[pos], s[pos+1], pos))
        except Exception as _err: # pylint: disable=broad-exception-caught
            if oldpos != badpos + badbytes and badbytes:
                if show_bad:
                    print('Bad bytes(%d at %x):' % (badbytes, badpos),
                          ', '.join('%02x' % c for c in s[badpos:badpos + badbytes])
                          )
                badbytes = 0
            if not badbytes:
                if show_bad:
                    sys.stdout.flush()
                    traceback.print_exc()
                badpos = oldpos # pylint: disable=unused-variable
            if oldpos < len_s:
                badbytes += 1
                pos = oldpos + 1
    t2 = time.perf_counter()
    if badbytes:
        if show_bad:
            print('Bad bytes(%d at %x):' % (badbytes, badpos),
                  ', '.join('%02x' % c for c in s[badpos:badpos + badbytes])
                  )
        badbytes = 0
    if pos != len(s):
        raise ValueError("Parser did not consume entire input: pos=%d, len=%d" % (pos, len(s)))

    # Resolve V2/V3 (c)-message variants — see spec/xrk_format.py
    # :_resolve_c_variants for the algorithm and accuracy notes. Each field
    # of a pair or orphan resolves to the channel it encodes
    # (_expansion_channel_index); sample rows are migrated into
    # acc.gc_data[2] (same normalized tc(4)+data(N) shape as V1 rows).
    if v2v3_by_cf:
        v2v3_cfs = set(v2v3_by_cf.keys())
        pairs = []
        orphans = []
        processed = set()
        for cf in sorted(v2v3_cfs):
            if cf in processed:
                continue
            low = cf & 0xF
            if low in (0x0, 0x8) and (cf | 0x4) in v2v3_cfs:
                partner = cf | 0x4
                pairs.append((cf, partner))
                processed.add(cf)
                processed.add(partner)
            elif low in (0x4, 0xC) and (cf & ~0x4) in v2v3_cfs:
                continue
            else:
                orphans.append(cf)
                processed.add(cf)

        # A field that does not resolve is left out of the map; no other
        # field moves.
        expansion_channel_map = {}
        for cf in [f for pair in pairs for f in pair] + orphans:
            ch_i = _expansion_channel_index(cf, channels)
            if ch_i >= 0:
                expansion_channel_map[cf] = ch_i

        # Collect per-channel samples with priority resolution: split each
        # payload into the channel's own samples and place them.
        per_channel = {}  # ch_idx -> dict[tc -> (bytes, priority)]
        for cf, entries in v2v3_by_cf.items():
            ch_i = expansion_channel_map.get(cf)
            if ch_i is None:
                continue
            width = channels[ch_i].size
            bucket = per_channel.setdefault(ch_i, {})
            for is_v2, base, start, payload in entries:
                if not is_v2:
                    start = _expansion_v3_anchor(start, base, width)
                    if start < 0:
                        continue  # no V3 sample before the session clock starts
                offsets, prio = _expansion_slots(is_v2, base, width)
                for offset, sample_bytes in zip(
                    offsets, _expansion_samples(is_v2, payload, width)
                ):
                    sample_tc = start + offset
                    existing = bucket.get(sample_tc)
                    if existing is None or prio > existing[1]:
                        bucket[sample_tc] = (sample_bytes, prio)

        # Migrate into acc.gc_data[2]. Each row = 4 bytes tc + N bytes data
        # (stride = add_helper - 8 matches process_channel's expectation).
        for ch_i, samples_dict in per_channel.items():
            if not samples_dict:
                continue  # every message of the channel carried no sample
            _resize_vaccum(acc.gc_data[2], ch_i)
            data_p = &acc.gc_data[2][ch_i]
            # Preserve V1's add_helper if already set; else initialize for V2/V3.
            if data_p.add_helper == 1:
                data_p.add_helper = channels[ch_i].size + 12
            for row_tc in sorted(samples_dict.keys()):
                if row_tc <= data_p.last_timecode:
                    continue
                data_p.last_timecode = row_tc
                tc_bytes = row_tc.to_bytes(4, 'little', signed=True)
                for tc_byte in tc_bytes:
                    data_p.data.push_back(tc_byte)
                for data_byte in samples_dict[row_tc][0]:
                    data_p.data.push_back(data_byte)

    # Compute time_offset from raw acc.gc_data buffers and GPS data. Channel
    # timecodes are not yet populated (process_channel runs later), so we scan
    # the accumulated raw data vectors directly.
    if channels:
        tc_min_candidates = [time_offset] if time_offset is not None else []
        # acc.gc_data[0..2]: first 4 bytes of .data are an int32 timecode
        for cat_idx in range(3):
            for acc_idx in range(acc.gc_data[cat_idx].size()):
                if acc.gc_data[cat_idx][acc_idx].data.size():
                    tc_ptr = <cython.int *>&acc.gc_data[cat_idx][acc_idx].data[0]
                    tc_min_candidates.append(tc_ptr[0])
        # acc.gc_data[3] (M messages): timecodes stored in separate vector
        for acc_idx in range(acc.gc_data[3].size()):
            if acc.gc_data[3][acc_idx].timecodes.size():
                tc_min_candidates.append(acc.gc_data[3][acc_idx].timecodes[0])
        # GPS messages: 56-byte records, first 4 bytes = int32 timecode
        if gpsmsg.size():
            tc_ptr = <cython.int *>&gpsmsg[0]
            tc_min_candidates.append(tc_ptr[0])
        time_offset = int(min(tc_min_candidates, default=0))
    acc.channels = channels
    acc.time_offset = time_offset
    process_group = acc.process_group
    process_channel = acc.process_channel

    # GPS records are not decoded here: the parser only collects them, and
    # aim_xrk() hands them (with the LAP-message lap table) to the Rust GPS
    # pipeline (_aim_xrk_rs.process_gps), shared with the Rust backend.
    laps = None
    if not channels:
        t4 = time.perf_counter()
        pass # nothing to do
    elif progress and _THREADS_AVAILABLE:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(2, os.cpu_count())) as worker:
            group_work = worker.map(process_group, [x for x in groups if x])
            channel_work = worker.map(process_channel,
                                      [x for x in channels if x and not x.group])
            laps = _get_laps(messages, time_offset)
            t4 = time.perf_counter()
            for i in group_work:
                pass
            for i in channel_work:
                pass
    else:
        for g in groups:
            if g: process_group(g)
        for c in channels:
            if c and not c.group: process_channel(c)
        t4 = time.perf_counter()
        laps = _get_laps(messages, time_offset)

    # Disambiguate duplicate long_names following the AIM DLL convention:
    # the first CHS occurrence (by channel index) keeps the plain name and
    # the k-th occurrence is exposed as "<name> dup <k>". Numbering runs
    # over ALL CHS entries in index order, data-bearing or not, matching
    # the DLL (observed: "Right_Btn_4_led dup 2" on the issue84 fixture).
    # Duplicates are genuinely distinct channels (own source_channel_id and
    # data stream), so none of them may be dropped. When the file carries GPS
    # data, the 14 GPS channels process_gps() will add own their canonical
    # names — a CHS channel colliding with one (e.g. GPS_InlineAcc on SFJ/86)
    # gets the suffix, keeping GPS_CHANNEL_NAMES semantics stable. Internal
    # channels keep their base name so the exclusion filter below still
    # applies. Reference: spec/xrk_format.py ParseResult.channel_display_names().
    _name_seen = {}
    if gpsmsg.size():
        for _gps_name in GPS_CHANNEL_NAMES:
            _name_seen[_gps_name] = 1
    for ch in channels:
        if not ch or ch.index < 0:
            continue
        _dup_k = _name_seen.get(ch.long_name, 0) + 1
        _name_seen[ch.long_name] = _dup_k
        if _dup_k > 1 and ch.long_name not in ('StrtRec', 'Master Clk'):
            ch.long_name = '%s dup %d' % (ch.long_name, _dup_k)

    return DataStream(
        channels={ch.long_name: ch for ch in channels
                  if ch and len(ch.sampledata)
                  and ch.long_name not in ('StrtRec', 'Master Clk')},
        messages=messages,
        laps=laps,
        time_offset=time_offset,
        gps_data=bytes(<cython.uchar[:gpsmsg.size()]> &gpsmsg[0]) if gpsmsg.size() else b"",
        gnfi_data=bytes(<cython.uchar[:gnfimsg.size()]> &gnfimsg[0]) if gnfimsg.size() else b"")

def _get_metadata(msg_by_type, channels=None):
    ret = {}
    for msg, name in [(_tokdec('RCR'), 'Driver'),
                      (_tokdec('VEH'), 'Vehicle'),
                      (_tokdec('TMD'), 'Log Date'),
                      (_tokdec('TMT'), 'Log Time'),
                      (_tokdec('VTY'), 'Session'),
                      (_tokdec('CMP'), 'Series'),
                      (_tokdec('NTE'), 'Long Comment'),
                      ]:
        if msg in msg_by_type:
            ret[name] = msg_by_type[msg][-1].content
    if _tokdec('TRK') in msg_by_type:
        ret['Venue'] = msg_by_type[_tokdec('TRK')][-1].content['name']
        # ignore the start/finish line?
    if _tokdec('ODO') in msg_by_type:
        for name, stats in msg_by_type[_tokdec('ODO')][-1].content.items():
            ret['Odo/%s Distance (km)' % name] = stats['dist'] / 1000
            ret['Odo/%s Time' % name] = '%d:%02d:%02d' % (stats['time'] // 3600,
                                                          stats['time'] // 60 % 60,
                                                          stats['time'] % 60)
    # Logger info from idn message
    if _tokdec('idn') in msg_by_type:
        idn_data = msg_by_type[_tokdec('idn')][-1].content
        if isinstance(idn_data, dict):
            ret['Logger ID'] = idn_data['logger_id']
            ret['Logger Model ID'] = idn_data['model_id']
            ret['Logger Model'] = _logger_models.get(idn_data['model_id'])
    # Device name from NDV message
    if _tokdec('NDV') in msg_by_type:
        ret['Device Name'] = msg_by_type[_tokdec('NDV')][-1].content
    # GPS receiver info from GPSR message
    if _tokdec('GPSR') in msg_by_type:
        gpsr_data = msg_by_type[_tokdec('GPSR')][-1].content
        if isinstance(gpsr_data, dict):
            ret['GPS Receiver'] = gpsr_data['type']
    # Expansion device info from ENF messages
    if _tokdec('ENF') in msg_by_type:
        expansion_devices = []
        for enf_msg in msg_by_type[_tokdec('ENF')]:
            if isinstance(enf_msg.content, dict):
                device = {}
                # Extract device properties from nested messages
                for tok_str, key in [('DBUN', 'Bus Unit'),
                                     ('DBUT', 'Bus Type'),
                                     ('DVER', 'Version'),
                                     ('MANL', 'Manufacturer'),
                                     ('MODL', 'Model')]:
                    tok = _tokdec(tok_str)
                    if tok in enf_msg.content and enf_msg.content[tok]:
                        device[key] = enf_msg.content[tok][-1].content
                if device:
                    expansion_devices.append(device)
        # Enrich with hardware IDs from iSLV messages (positional match)
        if _tokdec('iSLV') in msg_by_type:
            slave_msgs = [m for m in msg_by_type[_tokdec('iSLV')]
                          if isinstance(m.content, dict)]
            for i, device in enumerate(expansion_devices):
                if i < len(slave_msgs):
                    device['Logger ID'] = slave_msgs[i].content['logger_id']
                    device['Model ID'] = slave_msgs[i].content['model_id']
        if expansion_devices:
            ret['Expansion Devices'] = expansion_devices
    # Race mode from RACM message
    if _tokdec('RACM') in msg_by_type:
        for racm_msg in msg_by_type[_tokdec('RACM')]:
            if isinstance(racm_msg.content, str):
                ret['Race Mode'] = racm_msg.content
    # Vehicle electronics type from VET message
    if _tokdec('VET') in msg_by_type:
        vet = msg_by_type[_tokdec('VET')][-1].content
        ret['Vehicle Electronics Type'] = vet
    # Calibrations from CAL messages, cross-referenced with CHS channel data
    if _tokdec('CAL') in msg_by_type:
        # Build map from (cal_val_1, cal_val_2) -> channel name via CHS offsets 96-103
        cal_to_channel = {}
        if channels:
            for ch in channels.values():
                if hasattr(ch, 'unknown') and len(ch.unknown) >= 104:
                    f96, f100 = struct.unpack_from('<ff', ch.unknown, 96)
                    cal_to_channel[(f96, f100)] = ch.long_name
        calibrations = []
        for cal_msg in msg_by_type[_tokdec('CAL')]:
            if isinstance(cal_msg.content, dict):
                cal = dict(cal_msg.content)
                key = (cal['raw_1'], cal['raw_2'])
                if key in cal_to_channel:
                    cal['channel'] = cal_to_channel[key]
                calibrations.append(cal)
        if calibrations:
            ret['Calibrations'] = calibrations
    return ret

def _get_laps(msg_by_type, time_offset):
    """The lap table from LAP messages (companion.md section 7).

    Segment-0 LAP messages, deduplicated by lap number, one missing number
    inferred, times made session-relative, the first lap typed "out" when
    it starts at or before 0, numbers normalised to start at 0.

    This is only what the LAP messages say. The GPS steps -- typing the last
    lap "in" when the car ends far from start/finish, and detecting laps
    from the GPS track when there are no LAP messages -- are done by the
    Rust GPS pipeline (_aim_xrk_rs.process_gps), shared with the Rust backend.

    Returns:
        list of (num, start_time, end_time, lap_type) rows; empty when the
        file has no (segment-0) LAP messages.
    """
    lap_nums = []
    start_times = []
    end_times = []
    lap_types = []

    if _tokdec('LAP') in msg_by_type:
        for m in msg_by_type[_tokdec('LAP')]:
            # 2nd byte is segment #, see M4GT4
            # v2 (32-byte payload) carries the absolute end time at [28:32];
            # see spec/docs/unknown_regions.md ("LAP version 2").
            if len(m.content) >= 32:
                segment, lap, duration, end_time = struct.unpack_from('<xBHI20xI', m.content, 0)
            else:
                segment, lap, duration, end_time = struct.unpack('<xBHIxxxxxxxxI', m.content)
            end_time -= time_offset
            if segment:
                continue
            elif not lap_nums:
                pass
            elif lap_nums[-1] == lap:
                continue
            elif lap_nums[-1] + 1 == lap:
                pass
            elif lap_nums[-1] + 2 == lap:
                # emit inferred lap
                lap_nums.append(lap - 1)
                start_times.append(end_times[-1])
                end_times.append(end_time - duration)
                lap_types.append('full')
            else:
                raise ValueError('Lap gap from %d to %d' % (lap_nums[-1], lap))
            lap_nums.append(lap)
            start_times.append(end_time - duration)
            end_times.append(end_time)
            lap_types.append('full')

        # Classify first lap as "out" if it starts at or before time 0
        if lap_types and start_times[0] <= 0:
            lap_types[0] = 'out'

    # Normalize lap numbers to 0-based indexing (matches DLL behavior)
    if lap_nums:
        min_lap = min(lap_nums)
        lap_nums = [n - min_lap for n in lap_nums]

    return list(zip(lap_nums, start_times, end_times, lap_types))


def _channel_to_table(ch):
    """Convert a Channel object to a PyArrow table with metadata."""
    # Create metadata dict for the channel data field (without name, as it's the column name)
    meta = base.ChannelMetadata(
        units=ch.units if ch.size != 1 else '',
        dec_pts=ch.dec_pts,
        interpolate=ch.interpolate,
        function=ch.function,
        source_type=ch.source_type,
        source_channel_id=ch.source_channel_id,
        device_tag=ch.device_tag,
        cal_value_1=ch.cal_value_1,
        cal_value_2=ch.cal_value_2,
        display_range_min=ch.display_range_min,
        display_range_max=ch.display_range_max,
    )
    metadata = meta.to_field_metadata()
    
    # Determine the appropriate type for values based on the data
    if isinstance(ch.sampledata, memoryview):
        values_array = np.array(ch.sampledata)
    else:
        values_array = ch.sampledata
    
    # Create the schema with metadata on the channel data field
    # Use the actual channel name as the column name
    channel_field = pa.field(ch.long_name, pa.from_numpy_dtype(values_array.dtype), metadata=metadata)
    schema = pa.schema([
        pa.field('timecodes', pa.int64()),
        channel_field
    ])
    
    # Create the table with the channel name as the column name
    return pa.table({
        'timecodes': pa.array(ch.timecodes, type=pa.int64()),
        ch.long_name: pa.array(values_array)
    }, schema=schema)


def _decompress_if_zlib(data):
    """Decompress zlib-compressed data if detected, otherwise return as-is.
    
    XRZ files are XRK files compressed with zlib. They start with zlib magic
    bytes (0x78 followed by 0x01, 0x9C, or 0xDA).
    """
    if len(data) < 2:
        return data
    
    # Check for zlib magic bytes
    first_byte = data[0] if isinstance(data[0], int) else ord(data[0])
    second_byte = data[1] if isinstance(data[1], int) else ord(data[1])
    
    if first_byte == 0x78 and second_byte in (0x01, 0x9C, 0xDA):
        deco = zlib.decompressobj()
        try:
            return deco.decompress(bytes(data))
        except zlib.error:
            # Truncated stream - recover partial data
            return deco.flush()

    return data


class _open_xrk:
    """Context manager that opens an XRK/XRZ file, using mmap if available, falling back to read().
    
    This handles environments like JupyterLite where mmap may not be supported.
    Also accepts bytes or file-like objects directly.
    XRZ files (zlib-compressed XRK) are automatically decompressed.
    """
    def __init__(self, source):
        self._source = source
        self._file = None
        self._mmap = None
        self._data = None
    
    def __enter__(self):
        # Handle bytes input directly
        if isinstance(self._source, (bytes, bytearray)):
            self._data = _decompress_if_zlib(self._source)
            return self._data
        
        # Handle memoryview - convert to bytes for consistent handling
        if isinstance(self._source, memoryview):
            self._data = _decompress_if_zlib(bytes(self._source))
            return self._data
        
        # Handle file-like objects (BytesIO, etc.)
        if hasattr(self._source, 'read'):
            self._source.seek(0)
            self._data = _decompress_if_zlib(self._source.read())
            return self._data
        
        # Handle file path - try mmap first, fall back to read()
        self._file = open(self._source, 'rb')
        try:
            self._mmap = mmap.mmap(self._file.fileno(), 0, access=mmap.ACCESS_READ)
            # Check if zlib compressed - if so, decompress and use bytes instead of mmap
            if len(self._mmap) >= 2 and self._mmap[0] == 0x78 and self._mmap[1] in (0x01, 0x9C, 0xDA):
                deco = zlib.decompressobj()
                try:
                    self._data = deco.decompress(self._mmap[:])
                except zlib.error:
                    # Truncated stream - recover partial data
                    self._data = deco.flush()
                self._mmap.close()
                self._mmap = None
                return self._data
            return self._mmap
        except (OSError, ValueError):
            # mmap failed (e.g., JupyterLite/IDBFS) - fall back to read()
            self._file.seek(0)
            self._data = _decompress_if_zlib(self._file.read())
            return self._data
    
    def __exit__(self, exc_type, exc_val, exc_tb):
        if self._mmap is not None:
            self._mmap.close()
        if self._file is not None:
            self._file.close()
        return False


def _start_finish(msg_by_type):
    """Start/finish (latitude, longitude) in degrees from the last TRK message, or None."""
    trk_msgs = msg_by_type.get(_tokdec('TRK'))
    if not trk_msgs:
        return None
    track = trk_msgs[-1].content
    return (track['sf_lat'], track['sf_long'])


def aim_xrk(fname, progress=None):
    """Load an AIM XRK or XRZ file.
    
    Args:
        fname: Path to the XRK/XRZ file, or bytes/BytesIO containing file data
        progress: Optional progress callback
        
    Returns:
        LogFile object with channels, laps, and metadata
    """
    with _open_xrk(fname) as m:
        data = _decode_sequence(m, progress)

    channels = {ch.long_name: _channel_to_table(ch) for ch in data.channels.values()}
    laps = data.laps
    if laps is not None:
        # GPS channels, the timing fix and the GPS steps of the lap table come
        # from the Rust GPS pipeline, the same code the Rust backend runs.
        non_gps_end = [t.column('timecodes')[-1].as_py() for t in channels.values() if t.num_rows]
        gps_tables, laps = _aim_xrk_rs.process_gps(
            data.gps_data, data.gnfi_data, data.time_offset,
            max(non_gps_end) if non_gps_end else None,
            _start_finish(data.messages), laps)
        channels.update(gps_tables)

    return base.LogFile(
        channels,
        laps,
        _get_metadata(data.messages, data.channels),
        fname if not isinstance(fname, (bytes, bytearray, memoryview)) and not hasattr(fname, 'read') else "<bytes>")


def aim_track_dbg(fname):
    """Debug function to extract track data from an AIM XRK file."""
    with _open_xrk(fname) as m:
        data = _decode_sequence(m, None)
    return {_tokenc(k): v for k, v in data.messages.items()}


