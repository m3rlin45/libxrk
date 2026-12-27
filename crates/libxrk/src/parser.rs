//! Streaming state machine: scan for opcodes, accumulate channel data.
//!
//! Equivalent to `_decode_sequence()` in _aim_xrk_cy.pyx.
//! This is the core parsing engine that processes the XRK binary stream.

use std::collections::HashMap;

use crate::error::Error;
use crate::messages::{self, tokens, HeaderMessage, Payload};
use crate::payloads::chs::ChsPayload;
use crate::payloads::grp::GrpPayload;
use crate::payloads::lap::LapPayload;
use crate::tables;

/// Accumulator for a single channel or group's data messages.
#[derive(Debug)]
struct Accum {
    last_timecode: i32,
    /// For S/G/c messages: stride = data_size + header overhead
    add_helper: usize,
    /// M-message sample period in ms
    mms: u32,
    /// Raw accumulated data bytes (timecode + sample data interleaved)
    data: Vec<u8>,
    /// M-message timecodes (stored separately because M-messages expand)
    timecodes: Vec<i32>,
    /// V2/V3 (c) pending group of a channel, in its c accumulator
    /// (`expansion_message`): the V2's timecode and payload.
    exp_v2: Option<(i32, [u8; 4])>,
    /// The pending V3's payload.
    exp_v3: Option<[u8; 2]>,
}

impl Accum {
    fn new() -> Self {
        Accum {
            last_timecode: -1,
            add_helper: 1,
            mms: 0,
            data: Vec::new(),
            timecodes: Vec::new(),
            exp_v2: None,
            exp_v3: None,
        }
    }
}

/// Channel info accumulated during parsing.
#[derive(Debug, Clone)]
pub struct ChannelInfo {
    pub chs: ChsPayload,
    pub group_index: Option<u16>,
    pub group_offset: Option<usize>,
}

/// Group info accumulated during parsing.
#[derive(Debug, Clone)]
pub struct GroupInfo {
    pub grp: GrpPayload,
}

/// Result of parsing the stream — raw data before decode/Arrow conversion.
pub struct ParseResult {
    pub channels: HashMap<u16, ChannelInfo>,
    pub groups: HashMap<u16, GroupInfo>,
    pub header_messages: HashMap<u32, Vec<HeaderMessage>>,
    pub gps_data: Vec<u8>,
    pub gnfi_data: Vec<u8>,
    pub time_offset: i64,
    pub last_time: i64,
    /// Decoded channel data: channel_index -> (timecodes, sample_values)
    pub channel_data: HashMap<u16, ChannelData>,
    /// Lap info from LAP messages
    pub laps: Vec<LapInfo>,
    /// ENF sub-messages: each entry is the sub-parsed messages from one ENF message
    pub enf_sub_messages: Vec<HashMap<u32, Vec<HeaderMessage>>>,
    /// Byte runs the scanner could not interpret, as (offset, length) in the
    /// decompressed stream. Fragments of messages cut by a header record are
    /// not included — see `record_unparsed_run`.
    pub unparsed_runs: Vec<(usize, usize)>,
    /// Number of message fragments cut by header records that were skipped.
    pub fragments: usize,
}

/// Typed channel value storage — preserves the native Arrow type from each decoder.
pub enum ChannelValues {
    UInt8(Vec<u8>),
    UInt16(Vec<u16>),
    Int16(Vec<i16>),
    Int32(Vec<i32>),
    UInt32(Vec<u32>),
    Float16(Vec<half::f16>),
    Float32(Vec<f32>),
    Float64(Vec<f64>),
}

impl ChannelValues {
    /// Create a new typed vector with the right variant based on decoder/channel properties.
    ///
    /// `volts` is `ChsPayload::is_volts`: millivolts converted to volts (mV/1000).
    /// Such channels with integer decoders use Float64 (numpy 2.x: np.divide(int, 1000) → f64).
    /// Such channels with float decoders are Float32 (numpy 2.x: np.divide(f32, 1000) → f32);
    /// that includes float16 samples, widened first because mV/1000 is not a float16.
    /// Manual gear channels use UInt32.
    /// Otherwise: decoder type determines the variant; float16 samples (decoder 20) stay Float16.
    /// Reference: spec/docs/companion.md section 3.
    pub fn new(decoder_type: u8, volts: bool, is_manual: bool, capacity: usize) -> Self {
        if volts {
            // V conversion (mV→V via /1000): numpy 2.x scalar promotion rules
            // - int / int_scalar → float64
            // - float32 / int_scalar → float32
            return match decoder_type {
                6 | 20 => ChannelValues::Float32(Vec::with_capacity(capacity)),
                _ => ChannelValues::Float64(Vec::with_capacity(capacity)),
            };
        }
        if is_manual {
            return ChannelValues::UInt32(Vec::with_capacity(capacity));
        }
        match decoder_type {
            1 | 15 => ChannelValues::UInt16(Vec::with_capacity(capacity)),
            4 | 11 => ChannelValues::Int16(Vec::with_capacity(capacity)),
            6 => ChannelValues::Float32(Vec::with_capacity(capacity)),
            20 => ChannelValues::Float16(Vec::with_capacity(capacity)),
            13 => ChannelValues::UInt8(Vec::with_capacity(capacity)),
            _ => ChannelValues::Int32(Vec::with_capacity(capacity)),
        }
    }

    /// Push a decoded sample value into the typed vector.
    ///
    /// A sample of the vector's own variant is stored as it is. The parser
    /// always pairs a vector with the decoder that produces that variant
    /// (`new` and `decode_sample` take the same `decoder_type`), except where
    /// `new` deliberately picks a wider type: a "V" channel's Float32 or
    /// Float64 vector takes Float16, Float32, integer and gear samples, and
    /// widens them exactly. Every other `_` arm is a conversion for callers
    /// that push a sample of a different variant; the parser never reaches it.
    pub fn push(&mut self, val: crate::decoders::SampleValue) {
        use crate::decoders::SampleValue;
        match self {
            ChannelValues::Float64(v) => v.push(val.as_f64()),
            ChannelValues::UInt8(v) => match val {
                SampleValue::UInt8(x) => v.push(x),
                _ => v.push(val.as_f64() as u8),
            },
            ChannelValues::UInt16(v) => match val {
                SampleValue::UInt16(x) => v.push(x),
                _ => v.push(val.as_f64() as u16),
            },
            ChannelValues::Int16(v) => match val {
                SampleValue::Int16(x) => v.push(x),
                _ => v.push(val.as_f64() as i16),
            },
            ChannelValues::Int32(v) => match val {
                SampleValue::Int32(x) => v.push(x),
                _ => v.push(val.as_f64() as i32),
            },
            ChannelValues::UInt32(v) => match val {
                SampleValue::UInt32(x) => v.push(x),
                _ => v.push(val.as_f64() as u32),
            },
            ChannelValues::Float16(v) => match val {
                SampleValue::Float16(x) => v.push(x),
                // Not a round trip: a float16 sample took the arm above. This
                // narrows a sample of another variant, and f32 is the best
                // way in: it holds every variant a decoder produces exactly
                // (integers past 2^24 are far beyond the float16 range and
                // become infinity either way), and `from_f32` rounds
                // correctly, whereas half 2.7's `from_f64` drops the low 32
                // mantissa bits before it rounds.
                _ => v.push(half::f16::from_f32(val.as_f32())),
            },
            ChannelValues::Float32(v) => match val {
                SampleValue::Float32(x) => v.push(x),
                _ => v.push(val.as_f32()),
            },
        }
    }

    /// Push a zero/default value of the appropriate type.
    pub fn push_default(&mut self) {
        match self {
            ChannelValues::UInt8(v) => v.push(0),
            ChannelValues::UInt16(v) => v.push(0),
            ChannelValues::Int16(v) => v.push(0),
            ChannelValues::Int32(v) => v.push(0),
            ChannelValues::UInt32(v) => v.push(0),
            ChannelValues::Float16(v) => v.push(half::f16::ZERO),
            ChannelValues::Float32(v) => v.push(0.0),
            ChannelValues::Float64(v) => v.push(0.0),
        }
    }

    /// Apply mV→V conversion (divide by 1000). Valid for Float64 and Float32 variants.
    /// Replace non-finite float samples with NaN.
    ///
    /// Loggers write IEEE infinities into float channels as "no value"
    /// sentinels (fp16 0x7C00 on an unconnected External Voltage, fp32
    /// 0xFF800000 on CAN channels during bus dropouts). The AIM DLL returns
    /// 0.0 for those; libxrk reports NaN so they read as missing. Integer
    /// variants are untouched. See spec/docs/companion.md section 3.
    pub fn non_finite_to_nan(&mut self) {
        match self {
            ChannelValues::Float64(v) => {
                for val in v.iter_mut().filter(|x| !x.is_finite()) {
                    *val = f64::NAN;
                }
            }
            ChannelValues::Float32(v) => {
                for val in v.iter_mut().filter(|x| !x.is_finite()) {
                    *val = f32::NAN;
                }
            }
            ChannelValues::Float16(v) => {
                for val in v.iter_mut().filter(|x| !x.is_finite()) {
                    *val = half::f16::NAN;
                }
            }
            _ => {}
        }
    }

    pub fn apply_mv_to_v(&mut self) {
        match self {
            ChannelValues::Float64(v) => {
                for val in v.iter_mut() {
                    *val /= 1000.0;
                }
            }
            ChannelValues::Float32(v) => {
                for val in v.iter_mut() {
                    *val /= 1000.0;
                }
            }
            _ => {}
        }
    }
}

/// Decoded channel data ready for Arrow conversion.
pub struct ChannelData {
    pub timecodes: Vec<i64>,
    pub values: ChannelValues,
}

/// Processed lap info.
#[derive(Debug, Clone)]
pub struct LapInfo {
    pub segment: u8,
    pub lap_num: u16,
    pub duration: u32,
    pub end_time: u32,
}

/// Default number of bytes between two progress callbacks.
///
/// The previous value, 8 MB, meant no callback at all fired for any file
/// smaller than 8 MB — which is most single-session logs. 256 KB gives ~20
/// callbacks on a 5 MB file and ~160 on a 42 MB one, for no measurable cost.
pub const DEFAULT_PROGRESS_INTERVAL: usize = 262_144;

/// Lower bound on the progress interval, to keep a caller from asking for a
/// callback on every byte.
pub const MIN_PROGRESS_INTERVAL: usize = 4096;

/// Parse an XRK byte stream.
///
/// This is the main entry point equivalent to `_decode_sequence()`.
pub fn parse_xrk(
    data: &[u8],
    progress: Option<&dyn Fn(usize, usize)>,
) -> Result<ParseResult, Error> {
    parse_xrk_with_interval(data, progress, DEFAULT_PROGRESS_INTERVAL)
}

/// Parse an XRK byte stream, choosing how often `progress` is called.
///
/// `progress_interval` is clamped to [`MIN_PROGRESS_INTERVAL`].
pub fn parse_xrk_with_interval(
    data: &[u8],
    progress: Option<&dyn Fn(usize, usize)>,
    progress_interval: usize,
) -> Result<ParseResult, Error> {
    let progress_interval = progress_interval.max(MIN_PROGRESS_INTERVAL);
    let mut state = ParserState::new();

    // Pre-scan: learn channel structure from headers and count data sizes.
    // This allows pre-allocating accumulator Vecs to eliminate realloc churn
    // during the main scan (~22% of pure Rust time was in Vec::grow_amortized).
    let hints = prescan(data, &mut state);
    state.apply_prescan_hints(&hints);

    let final_pos = scan_stream(data, &mut state, progress, progress_interval);
    if final_pos != data.len() {
        return Err(Error::InvalidData(format!(
            "Parser did not consume entire input: pos={}, len={}",
            final_pos,
            data.len()
        )));
    }
    state.finalize()
}

/// Internal parser state.
struct ParserState {
    /// Four accumulator categories:
    /// [0] = G messages (groups), [1] = S messages (samples),
    /// [2] = c messages (expansion), [3] = M messages (multi-sample)
    gc_data: [Vec<Accum>; 4],
    channels: HashMap<u16, ChannelInfo>,
    groups: HashMap<u16, GroupInfo>,
    header_messages: HashMap<u32, Vec<HeaderMessage>>,
    gps_data: Vec<u8>,
    gnfi_data: Vec<u8>,
    /// Channel sizes: channel_index -> data_size in bytes
    channel_sizes: HashMap<u16, u8>,
    /// Group sizes: group_index -> total data size
    group_sizes: HashMap<u16, usize>,
    time_offset: Option<i64>,
    last_time: Option<i64>,
    /// ENF sub-messages: each entry is the sub-parsed messages from one ENF message
    enf_sub_messages: Vec<HashMap<u32, Vec<HeaderMessage>>>,
    /// See `ParseResult::unparsed_runs`.
    unparsed_runs: Vec<(usize, usize)>,
    /// See `ParseResult::fragments`.
    fragments: usize,
    /// True for the throwaway state of a nested CNF/ENF scan. Its channels
    /// are merged into the top-level state, which is the one that reports
    /// warnings about them, so each is printed once per parse.
    quiet: bool,
}

/// Pre-scan results used to pre-allocate accumulator capacity.
/// Uses Vec<usize> indexed by channel index for O(1) access (no hashing).
struct PrescanResult {
    /// Total data bytes per accumulator category [0..4] per index.
    data_bytes: [Vec<usize>; 4],
    /// M-message timecode count per channel index.
    m_timecode_count: Vec<usize>,
    /// Total GPS payload bytes.
    gps_bytes: usize,
    /// Total GNFI payload bytes.
    gnfi_bytes: usize,
}

impl PrescanResult {
    fn new() -> Self {
        PrescanResult {
            data_bytes: [Vec::new(), Vec::new(), Vec::new(), Vec::new()],
            m_timecode_count: Vec::new(),
            gps_bytes: 0,
            gnfi_bytes: 0,
        }
    }

    #[inline]
    fn add_data_bytes(&mut self, cat: usize, idx: usize, bytes: usize) {
        if self.data_bytes[cat].len() <= idx {
            self.data_bytes[cat].resize(idx + 1, 0);
        }
        self.data_bytes[cat][idx] += bytes;
    }

    #[inline]
    fn add_timecodes(&mut self, idx: usize, count: usize) {
        if self.m_timecode_count.len() <= idx {
            self.m_timecode_count.resize(idx + 1, 0);
        }
        self.m_timecode_count[idx] += count;
    }
}

impl ParserState {
    fn new() -> Self {
        ParserState {
            gc_data: [Vec::new(), Vec::new(), Vec::new(), Vec::new()],
            channels: HashMap::new(),
            groups: HashMap::new(),
            header_messages: HashMap::new(),
            gps_data: Vec::new(),
            gnfi_data: Vec::new(),
            channel_sizes: HashMap::new(),
            group_sizes: HashMap::new(),
            time_offset: None,
            last_time: None,
            enf_sub_messages: Vec::new(),
            unparsed_runs: Vec::new(),
            fragments: 0,
            quiet: false,
        }
    }

    /// State for scanning the payload of a CNF or ENF message.
    fn new_nested() -> Self {
        ParserState {
            quiet: true,
            ..ParserState::new()
        }
    }

    fn ensure_accum(&mut self, cat: usize, idx: usize) {
        while self.gc_data[cat].len() <= idx {
            self.gc_data[cat].push(Accum::new());
        }
    }

    /// Pre-allocate accumulator Vecs based on prescan byte counts.
    fn apply_prescan_hints(&mut self, hints: &PrescanResult) {
        for cat in 0..4 {
            for (idx, &bytes) in hints.data_bytes[cat].iter().enumerate() {
                if bytes > 0 && idx < self.gc_data[cat].len() {
                    self.gc_data[cat][idx].data.reserve(bytes);
                }
            }
        }
        for (idx, &count) in hints.m_timecode_count.iter().enumerate() {
            if count > 0 && idx < self.gc_data[3].len() {
                self.gc_data[3][idx].timecodes.reserve(count);
            }
        }
        self.gps_data.reserve(hints.gps_bytes);
        self.gnfi_data.reserve(hints.gnfi_bytes);
    }

    fn register_chs(&mut self, chs: &ChsPayload) {
        let idx = chs.index as usize;
        // The prescan and the main scan both register every channel, and a
        // file can repeat its CNF block: warn on the first registration only.
        let warn = !self.quiet && !self.channels.contains_key(&chs.index);

        // A later re-definition of an existing index reflects the logger's
        // current configuration: the last write wins on names. The AIM
        // official sample renames "Temperature 1" -> "Exhaust Temp" in its
        // final CNF, and the official DLL exposes the new name carrying
        // the full data stream. Other CHS fields and the accumulator
        // layout are assumed stable across re-definitions. Matches the
        // spec's _merge_cnf_result and the Cython backend.
        if let Some(existing) = self.channels.get_mut(&chs.index) {
            existing.chs.short_name_raw = chs.short_name_raw;
            existing.chs.long_name_raw = chs.long_name_raw;
        }

        // Warn for unknown unit types (I)
        if warn && !tables::is_known_unit(chs.unit_type_byte) {
            eprintln!(
                "Unknown units[{}] for {}",
                chs.unit_type_byte & 0x7F,
                chs.long_name()
            );
        }

        // Warn for non-zero CHS padding bytes (I)
        let has_nonzero_pad = chs._pad_2_4.iter().any(|&b| b != 0)
            || chs._pad_17_20.iter().any(|&b| b != 0)
            || chs._pad_21_24.iter().any(|&b| b != 0)
            || chs._pad_56_64.iter().any(|&b| b != 0)
            || chs._pad_70_72.iter().any(|&b| b != 0)
            || chs._pad_73_76.iter().any(|&b| b != 0)
            || chs._pad_85_88.iter().any(|&b| b != 0)
            || chs._pad_93_96.iter().any(|&b| b != 0);
        if warn && has_nonzero_pad {
            let mut details = Vec::new();
            for (base, pad) in [
                (2usize, &chs._pad_2_4[..]),
                (17, &chs._pad_17_20[..]),
                (21, &chs._pad_21_24[..]),
                (56, &chs._pad_56_64[..]),
                (70, &chs._pad_70_72[..]),
                (73, &chs._pad_73_76[..]),
                (85, &chs._pad_85_88[..]),
                (93, &chs._pad_93_96[..]),
            ] {
                for (i, &b) in pad.iter().enumerate() {
                    if b != 0 {
                        details.push(format!("[{}]=0x{:02x}", base + i, b));
                    }
                }
            }
            eprintln!(
                "CHS padding non-zero for channel {}: {}. \
                 Please report at https://github.com/m3rlin45/libxrk/issues with your XRK file.",
                chs.long_name(),
                details.join(", ")
            );
        }

        // Register in channel_sizes
        self.channel_sizes.insert(chs.index, chs.data_size);

        // Set up accumulators for S, c, M message categories
        // S messages: add_helper = data_size + 9 (2 op + 4 tc + 2 idx + 1 close)
        self.ensure_accum(1, idx);
        self.gc_data[1][idx].add_helper = chs.data_size as usize + 9;

        // c messages: add_helper = data_size + 12; mms times V2/V3 samples
        // (expansion_message).
        self.ensure_accum(2, idx);
        self.gc_data[2][idx].add_helper = chs.data_size as usize + 12;
        self.gc_data[2][idx].mms = chs.mms();

        // M messages: add_helper = data_size (just the sample data per count)
        self.ensure_accum(3, idx);
        self.gc_data[3][idx].add_helper = chs.data_size as usize;
        self.gc_data[3][idx].mms = chs.mms();

        // Store channel info
        self.channels
            .entry(chs.index)
            .or_insert_with(|| ChannelInfo {
                chs: chs.clone(),
                group_index: None,
                group_offset: None,
            });
    }

    fn register_grp(&mut self, grp: &GrpPayload) {
        let idx = grp.index as usize;

        // Compute group data size from member channels
        let grp_size: usize = grp
            .channel_indices
            .iter()
            .map(|&ch| *self.channel_sizes.get(&ch).unwrap_or(&0) as usize)
            .sum();

        self.group_sizes.insert(grp.index, grp_size);

        // Set up G message accumulator: add_helper = 9 + grp_size
        // (2 op + 4 tc + 2 idx + grp_size + 1 close)
        self.ensure_accum(0, idx);
        self.gc_data[0][idx].add_helper = 9 + grp_size;

        // Assign group membership to channels
        let mut offset = 6; // initial offset within G message data
        for &ch_idx in &grp.channel_indices {
            if let Some(ch_info) = self.channels.get_mut(&ch_idx) {
                ch_info.group_index = Some(grp.index);
                ch_info.group_offset = Some(offset);
                offset += ch_info.chs.data_size as usize;
            }
        }

        self.groups
            .insert(grp.index, GroupInfo { grp: grp.clone() });
    }

    fn finalize(self) -> Result<ParseResult, Error> {
        // Compute time_offset and last_time
        let mut tc_min_candidates: Vec<i64> = Vec::new();
        let mut tc_max_candidates: Vec<i64> = Vec::new();

        if let Some(to) = self.time_offset {
            tc_min_candidates.push(to);
        }
        if let Some(lt) = self.last_time {
            tc_max_candidates.push(lt);
        }

        // Scan gc_data[0..2] for first/last timecodes
        for cat_idx in 0..3 {
            for acc in &self.gc_data[cat_idx] {
                if !acc.data.is_empty() {
                    let stride = acc.add_helper - if cat_idx < 2 { 3 } else { 8 };
                    if stride == 0 {
                        continue;
                    }
                    // First timecode
                    if acc.data.len() >= 4 {
                        let tc = i32::from_le_bytes([
                            acc.data[0],
                            acc.data[1],
                            acc.data[2],
                            acc.data[3],
                        ]);
                        tc_min_candidates.push(tc as i64);
                    }
                    // Last timecode
                    let n_rows = acc.data.len() / stride;
                    if n_rows > 0 {
                        let last_offset = (n_rows - 1) * stride;
                        if last_offset + 4 <= acc.data.len() {
                            let tc = i32::from_le_bytes([
                                acc.data[last_offset],
                                acc.data[last_offset + 1],
                                acc.data[last_offset + 2],
                                acc.data[last_offset + 3],
                            ]);
                            tc_max_candidates.push(tc as i64);
                        }
                    }
                }
            }
        }

        // gc_data[3] (M messages): timecodes in separate vector
        for acc in &self.gc_data[3] {
            if !acc.timecodes.is_empty() {
                tc_min_candidates.push(acc.timecodes[0] as i64);
                tc_max_candidates.push(*acc.timecodes.last().unwrap_or(&0) as i64);
            }
        }

        // GPS messages: 56-byte records, first 4 bytes = int32 timecode
        if self.gps_data.len() >= 56 {
            let tc = i32::from_le_bytes([
                self.gps_data[0],
                self.gps_data[1],
                self.gps_data[2],
                self.gps_data[3],
            ]);
            tc_min_candidates.push(tc as i64);
            let last_offset = self.gps_data.len() - 56;
            let tc = i32::from_le_bytes([
                self.gps_data[last_offset],
                self.gps_data[last_offset + 1],
                self.gps_data[last_offset + 2],
                self.gps_data[last_offset + 3],
            ]);
            tc_max_candidates.push(tc as i64);
        }

        let time_offset = tc_min_candidates.into_iter().min().unwrap_or(0);
        let last_time = tc_max_candidates.into_iter().max().unwrap_or(0);

        // Now decode channels
        let channel_data =
            decode_all_channels(&self.gc_data, &self.channels, &self.groups, time_offset)?;

        // Extract and process lap info from LAP messages
        let laps = process_laps(&self.header_messages, time_offset);

        Ok(ParseResult {
            channels: self.channels,
            groups: self.groups,
            header_messages: self.header_messages,
            gps_data: self.gps_data,
            gnfi_data: self.gnfi_data,
            time_offset,
            last_time,
            channel_data,
            laps,
            enf_sub_messages: self.enf_sub_messages,
            unparsed_runs: self.unparsed_runs,
            fragments: self.fragments,
        })
    }
}

/// Fast pre-scan to count data sizes per channel, enabling pre-allocation.
///
/// Processes header messages (CHS/GRP/CNF) to learn channel structure, then
/// counts bytes for each data message type. Over-counts slightly (ignores
/// timecode dedup/overlap) which is intentional — extra capacity is harmless.
fn prescan(data: &[u8], state: &mut ParserState) -> PrescanResult {
    let mut hints = PrescanResult::new();
    let len = data.len();
    let mut pos: usize = 0;

    while pos < len {
        if pos + 3 > len {
            pos += 1;
            continue;
        }

        let op0 = data[pos];
        let op1 = data[pos + 1];

        if op0 == b'(' {
            match op1 {
                b'G' => {
                    if pos + 9 <= len {
                        let index = u16::from_le_bytes([data[pos + 6], data[pos + 7]]) as usize;
                        if index < state.gc_data[0].len() {
                            let total_size = state.gc_data[0][index].add_helper;
                            if total_size > 3
                                && pos + total_size <= len
                                && data[pos + total_size - 1] == b')'
                            {
                                hints.add_data_bytes(0, index, total_size - 3);
                                pos += total_size;
                                continue;
                            }
                        }
                    }
                }
                b'S' => {
                    if pos + 9 <= len {
                        let index = u16::from_le_bytes([data[pos + 6], data[pos + 7]]) as usize;
                        if index < state.gc_data[1].len() {
                            let total_size = state.gc_data[1][index].add_helper;
                            if total_size > 3
                                && pos + total_size <= len
                                && data[pos + total_size - 1] == b')'
                            {
                                hints.add_data_bytes(1, index, total_size - 3);
                                pos += total_size;
                                continue;
                            }
                        }
                    }
                }
                b'M' => {
                    if pos + 11 <= len {
                        let index = u16::from_le_bytes([data[pos + 6], data[pos + 7]]) as usize;
                        let count = u16::from_le_bytes([data[pos + 8], data[pos + 9]]) as usize;
                        if index < state.gc_data[3].len() {
                            let sample_size = state.gc_data[3][index].add_helper;
                            let mms = state.gc_data[3][index].mms;
                            if mms > 0 && sample_size > 0 {
                                let total_size = 10 + sample_size * count + 1;
                                if pos + total_size <= len && data[pos + total_size - 1] == b')' {
                                    hints.add_data_bytes(3, index, sample_size * count);
                                    hints.add_timecodes(index, count);
                                    pos += total_size;
                                    continue;
                                }
                            }
                        }
                    }
                }
                b'c' => {
                    if pos + 7 <= len {
                        let unk1 = data[pos + 2];
                        let channel_field = u16::from_le_bytes([data[pos + 3], data[pos + 4]]);
                        let unk3 = data[pos + 5];
                        let unk4 = data[pos + 6];
                        if unk3 == 0x84 {
                            // V1 prescan (existing): count payload bytes for
                            // the resolved channel_index's gc_data[2] slot.
                            if unk1 == 0 && unk4 == 6 && (channel_field & 7) == 4 {
                                let index = (channel_field >> 3) as usize;
                                if index < state.gc_data[2].len() {
                                    let total_size = state.gc_data[2][index].add_helper;
                                    if total_size > 8
                                        && pos + total_size <= len
                                        && data[pos + total_size - 1] == b')'
                                    {
                                        hints.add_data_bytes(2, index, total_size - 8);
                                        pos += total_size;
                                        continue;
                                    }
                                }
                            }
                            // V2/V3 prescan: at most payload / width samples,
                            // each a V1-layout row (4-byte timecode + width),
                            // on the channel the field encodes. Over-counting
                            // (dropped fragments, overlaps) is harmless.
                            let (size, payload): (usize, usize) = match (unk1, unk4) {
                                (0, 8) => (16, 4),
                                (1, 2) => (10, 2),
                                _ => (0, 0),
                            };
                            if size > 0 && pos + size <= len && data[pos + size - 1] == b')' {
                                if let Some(index) = expansion_accum_index(channel_field, state) {
                                    let width = state.gc_data[2][index].add_helper - 12;
                                    if let Some(rows) = payload.checked_div(width) {
                                        hints.add_data_bytes(2, index, rows * (width + 4));
                                    }
                                }
                                pos += size;
                                continue;
                            }
                        }
                    }
                }
                _ => {}
            }
        } else if op0 == b'<' && op1 == b'h' {
            if let Ok((msg, consumed)) = HeaderMessage::parse(data, pos) {
                prescan_header_message(&msg, state, &mut hints);
                pos += consumed;
                continue;
            }
        }

        pos += 1;
    }

    hints
}

/// Handle a header message during prescan: register channels/groups, count GPS/GNFI bytes.
fn prescan_header_message(msg: &HeaderMessage, state: &mut ParserState, hints: &mut PrescanResult) {
    let token = msg.token;

    if token == tokens::gps() || token == tokens::gps1() {
        hints.gps_bytes += msg.payload.len();
        return;
    }
    if token == tokens::gnfi() {
        hints.gnfi_bytes += msg.payload.len();
        return;
    }
    if token == tokens::cnf() {
        // Recursively discover channels from CNF payload.
        let mut sub_state = ParserState::new_nested();
        scan_stream(
            &msg.payload,
            &mut sub_state,
            None,
            DEFAULT_PROGRESS_INTERVAL,
        );
        for ch_info in sub_state.channels.values() {
            if !state.channels.contains_key(&ch_info.chs.index) {
                state.register_chs(&ch_info.chs);
            }
        }
        for grp_info in sub_state.groups.values() {
            if !state.groups.contains_key(&grp_info.grp.index) {
                state.register_grp(&grp_info.grp);
            }
        }
        return;
    }

    let payload = messages::dispatch_payload(msg);
    match &payload {
        Payload::Chs(chs) => state.register_chs(chs),
        Payload::Grp(grp) => state.register_grp(grp),
        _ => {}
    }
}

/// Account for a run of bytes the scanner had to skip to resynchronise.
///
/// The logger writes messages over one another. The trailer (RCR, VEH, CMP,
/// ...) is appended wherever recording stopped, cutting the last message
/// short; the ODO record that closes the header block lands on the first GPS
/// record or sample message; and mid-stream, a message is sometimes written
/// over the head of the one before it. The cut message leaves a *fragment*:
/// its head (opcode and first fields, ending where the next record begins)
/// or its tail (last fields and the closing `)` or `>`, starting where the
/// overwriting message ends). In an 812-file corpus every unparseable run
/// but two was such a fragment. They are expected, carry no recoverable
/// data, and are counted rather than reported.
///
/// A head fragment starts with a message opcode (`(S`, `(M`, `(G`, `(c`, `<h`,
/// or a lone `(` / `<`) and runs into a header record or the end of the
/// stream (`before_header`). A tail fragment does not start with an opcode
/// and ends with a message terminator (`)` or `>`); a tail may begin with a
/// stray `(` or `<` byte, which is why the opcode pair is required. Anything
/// else — in particular a complete-looking `(...)` message that failed to
/// parse, which is what an unhandled message variant (#77) or a damaged
/// message looks like — is reported as bad bytes.
/// See spec/docs/companion.md §10.
fn record_unparsed_run(
    data: &[u8],
    bad_pos: usize,
    bad_count: usize,
    before_header: bool,
    state: &mut ParserState,
) {
    if bad_count == 0 {
        return;
    }
    let run = &data[bad_pos..bad_pos + bad_count];
    let starts_a_message = match run {
        [b'(', b'S' | b'M' | b'G' | b'c', ..] | [b'<', b'h', ..] => true,
        [b'(' | b'<'] => true,
        _ => false,
    };
    let ends_a_message = matches!(run[run.len() - 1], b')' | b'>');
    let head_fragment = starts_a_message && before_header;
    let tail_fragment = !starts_a_message && ends_a_message;
    if head_fragment || tail_fragment {
        state.fragments += 1;
        return;
    }
    state.unparsed_runs.push((bad_pos, bad_count));
    let hex: Vec<String> = run.iter().map(|b| format!("{:02x}", b)).collect();
    eprintln!(
        "Bad bytes({} at {:x}): {}",
        bad_count,
        bad_pos,
        hex.join(", ")
    );
}

/// Scan the byte stream and populate the parser state.
/// Returns the final position after scanning.
fn scan_stream(
    data: &[u8],
    state: &mut ParserState,
    progress: Option<&dyn Fn(usize, usize)>,
    progress_interval: usize,
) -> usize {
    let len = data.len();
    let mut pos: usize = 0;
    let mut bad_pos: usize = 0;
    let mut bad_count: usize = 0;
    let mut next_progress: usize = progress_interval;

    while pos < len {
        if pos + 3 > len {
            if bad_count == 0 {
                bad_pos = pos;
            }
            bad_count += 1;
            pos += 1;
            continue;
        }

        let op0 = data[pos];
        let op1 = data[pos + 1];

        // Try to match opcodes
        if op0 == b'(' {
            match op1 {
                b'G' => {
                    // G message: group data
                    if let Some(consumed) = try_parse_g_message(data, pos, state) {
                        record_unparsed_run(data, bad_pos, bad_count, false, state);
                        bad_count = 0;
                        pos += consumed;
                        continue;
                    }
                }
                b'S' => {
                    // S message: single channel sample
                    if let Some(consumed) = try_parse_s_message(data, pos, state) {
                        record_unparsed_run(data, bad_pos, bad_count, false, state);
                        bad_count = 0;
                        pos += consumed;
                        continue;
                    }
                }
                b'M' => {
                    // M message: multi-sample burst
                    if let Some(consumed) = try_parse_m_message(data, pos, state) {
                        record_unparsed_run(data, bad_pos, bad_count, false, state);
                        bad_count = 0;
                        pos += consumed;
                        continue;
                    }
                }
                b'c' => {
                    // c message: expansion device channel
                    if let Some(consumed) = try_parse_c_message(data, pos, state) {
                        record_unparsed_run(data, bad_pos, bad_count, false, state);
                        bad_count = 0;
                        pos += consumed;
                        continue;
                    }
                }
                _ => {}
            }
        } else if op0 == b'<' && op1 == b'h' {
            // Header message
            if pos >= next_progress {
                next_progress += progress_interval;
                if let Some(ref cb) = progress {
                    cb(pos, len);
                }
            }

            if let Ok((msg, consumed)) = HeaderMessage::parse(data, pos) {
                record_unparsed_run(data, bad_pos, bad_count, true, state);
                bad_count = 0;
                handle_header_message(&msg, state);
                pos += consumed;
                continue;
            }
        }

        // No match — bad byte
        if bad_count == 0 {
            bad_pos = pos;
        }
        bad_count += 1;
        pos += 1;
    }

    // Whatever is left runs into the end of the stream.
    record_unparsed_run(data, bad_pos, bad_count, true, state);

    pos
}

/// Handle a parsed header message: dispatch payload and update state.
fn handle_header_message(msg: &HeaderMessage, state: &mut ParserState) {
    let token = msg.token;

    // GPS fast path
    if token == tokens::gps() || token == tokens::gps1() {
        state.gps_data.extend_from_slice(&msg.payload);
        return;
    }

    // GNFI fast path
    if token == tokens::gnfi() {
        state.gnfi_data.extend_from_slice(&msg.payload);
        return;
    }

    // CNF: recursive parse
    if token == tokens::cnf() {
        // Reset last_timecode for all accumulators (timecodes may restart)
        for cat in &mut state.gc_data {
            for acc in cat.iter_mut() {
                acc.last_timecode = -1;
            }
        }

        // Recursively parse the CNF payload
        let mut sub_state = ParserState::new_nested();
        scan_stream(
            &msg.payload,
            &mut sub_state,
            None,
            DEFAULT_PROGRESS_INTERVAL,
        );

        // Merge CHS and GRP from sub-parse. A later CNF re-definition wins
        // on names (matching the AIM DLL, which exposes the renamed channel
        // carrying the full data stream); other fields and the accumulator
        // layout stay as first registered.
        for (idx, ch_info) in &sub_state.channels {
            if let Some(existing) = state.channels.get_mut(idx) {
                existing.chs.short_name_raw = ch_info.chs.short_name_raw;
                existing.chs.long_name_raw = ch_info.chs.long_name_raw;
            } else {
                state.register_chs(&ch_info.chs);
            }
        }
        for (idx, grp_info) in &sub_state.groups {
            if !state.groups.contains_key(idx) {
                state.register_grp(&grp_info.grp);
            }
        }

        // The Cython parser only extracts CHS/GRP from CNF sub-parses;
        // all other message types (LAP, TRK, etc.) are discarded.
        // Do NOT merge sub-messages into the main header_messages.
        return;
    }

    // ENF: recursive parse — store sub-messages separately per ENF
    if token == tokens::enf() {
        let mut sub_state = ParserState::new_nested();
        scan_stream(
            &msg.payload,
            &mut sub_state,
            None,
            DEFAULT_PROGRESS_INTERVAL,
        );
        // Store each ENF's sub-messages separately for expansion device extraction
        state.enf_sub_messages.push(sub_state.header_messages);
        return;
    }

    // Dispatch payload for state updates
    let payload = messages::dispatch_payload(msg);

    match &payload {
        Payload::Chs(chs) => {
            state.register_chs(chs);
        }
        Payload::Grp(grp) => {
            state.register_grp(grp);
        }
        Payload::Lap(lap) => {
            // Track time_offset from first LAP message
            // Convert to i64 BEFORE subtraction to avoid u32 underflow
            // (duration can exceed end_time in some LAP records)
            if state.time_offset.is_none() {
                state.time_offset = Some(lap.end_time as i64 - lap.duration as i64);
            }
            state.last_time = Some(lap.end_time as i64);
        }
        Payload::EmbeddedIdn(idn) => {
            // SRC/iSLV messages contain embedded idn data.
            // SRC messages should also store their idn under the 'idn' token
            // to match Cython behavior (used for Logger ID metadata extraction).
            if token == tokens::src() {
                // Create a synthetic idn HeaderMessage
                let synthetic_msg = HeaderMessage {
                    token: tokens::idn(),
                    version: msg.version,
                    payload: msg.payload[6..].to_vec(), // Skip the 6-byte header (idn + ver + len)
                };
                state
                    .header_messages
                    .entry(tokens::idn())
                    .or_default()
                    .push(synthetic_msg);
            }
            // Also store under original token for iSLV extraction
            let _ = idn; // used above
        }
        _ => {}
    }

    // Store message for metadata extraction
    state
        .header_messages
        .entry(token)
        .or_default()
        .push(msg.clone());
}

/// Try to parse a G (group) message at the given position.
/// Returns bytes consumed on success.
fn try_parse_g_message(data: &[u8], pos: usize, state: &mut ParserState) -> Option<usize> {
    // (G + timecode(4) + index(2) + data(N) + )
    if pos + 9 > data.len() {
        return None;
    }

    let timecode = i32::from_le_bytes([data[pos + 2], data[pos + 3], data[pos + 4], data[pos + 5]]);
    let index = u16::from_le_bytes([data[pos + 6], data[pos + 7]]) as usize;

    if index >= state.gc_data[0].len() {
        return None;
    }

    let total_size = state.gc_data[0][index].add_helper;
    if pos + total_size > data.len() {
        return None;
    }
    if data[pos + total_size - 1] != b')' {
        return None;
    }

    let acc = &mut state.gc_data[0][index];
    if timecode > acc.last_timecode {
        acc.last_timecode = timecode;
        // Append timecode + data (skip opcode 2 bytes, include tc+idx+data)
        acc.data
            .extend_from_slice(&data[pos + 2..pos + total_size - 1]);
    }

    Some(total_size)
}

/// Try to parse an S (single sample) message.
fn try_parse_s_message(data: &[u8], pos: usize, state: &mut ParserState) -> Option<usize> {
    if pos + 9 > data.len() {
        return None;
    }

    let timecode = i32::from_le_bytes([data[pos + 2], data[pos + 3], data[pos + 4], data[pos + 5]]);
    let index = u16::from_le_bytes([data[pos + 6], data[pos + 7]]) as usize;

    if index >= state.gc_data[1].len() {
        return None;
    }

    let total_size = state.gc_data[1][index].add_helper;
    if pos + total_size > data.len() {
        return None;
    }
    if data[pos + total_size - 1] != b')' {
        return None;
    }

    let acc = &mut state.gc_data[1][index];
    if timecode > acc.last_timecode {
        acc.last_timecode = timecode;
        acc.data
            .extend_from_slice(&data[pos + 2..pos + total_size - 1]);
    }

    Some(total_size)
}

/// Try to parse an M (multi-sample) message.
fn try_parse_m_message(data: &[u8], pos: usize, state: &mut ParserState) -> Option<usize> {
    if pos + 11 > data.len() {
        return None;
    }

    let timecode = i32::from_le_bytes([data[pos + 2], data[pos + 3], data[pos + 4], data[pos + 5]]);
    let index = u16::from_le_bytes([data[pos + 6], data[pos + 7]]) as usize;
    let count = u16::from_le_bytes([data[pos + 8], data[pos + 9]]) as usize;

    if index >= state.gc_data[3].len() {
        return None;
    }

    let sample_size = state.gc_data[3][index].add_helper;
    let mms = state.gc_data[3][index].mms;
    if mms == 0 {
        // Warn about missing sample period (G) — matches Cython error-recovery behavior
        let ch_name = state
            .channels
            .get(&(index as u16))
            .map(|c| c.chs.long_name())
            .unwrap_or_else(|| "unknown".to_string());
        eprintln!("No ms understood for channel {}", ch_name);
        return None;
    }

    let total_size = 10 + sample_size * count + 1; // header + data + ')'
    if pos + total_size > data.len() {
        return None;
    }
    if data[pos + total_size - 1] != b')' {
        return None;
    }

    let acc = &mut state.gc_data[3][index];

    // Compute how many samples to skip (overlap with already-accepted data)
    let m_skip = if timecode <= acc.last_timecode && mms > 0 {
        ((acc.last_timecode - timecode) as u32 / mms + 1) as usize
    } else {
        0
    };

    if m_skip < count {
        acc.last_timecode = timecode + (count as i32 - 1) * mms as i32;

        // Add timecodes for non-skipped samples
        for m_tc in m_skip..count {
            acc.timecodes.push(timecode + m_tc as i32 * mms as i32);
        }

        // Add data for non-skipped samples
        let data_start = pos + 10 + m_skip * sample_size;
        let data_end = pos + 10 + count * sample_size;
        acc.data.extend_from_slice(&data[data_start..data_end]);
    }

    Some(total_size)
}

/// Try to parse a c (expansion channel) message.
///
/// Three variants coexist on AIM loggers — see spec/docs/unknown_regions.md.
/// Dispatches on (unk1, unk4). V1 writes into gc_data[2] directly; V2/V3
/// join their channel's pending group (`expansion_message`), whose samples
/// go into the same accumulator.
fn try_parse_c_message(data: &[u8], pos: usize, state: &mut ParserState) -> Option<usize> {
    if pos + 7 > data.len() {
        return None;
    }

    let unk1 = data[pos + 2];
    let channel_field = u16::from_le_bytes([data[pos + 3], data[pos + 4]]);
    let unk3 = data[pos + 5];
    let unk4 = data[pos + 6];
    if unk3 != 0x84 {
        return None;
    }

    match (unk1, unk4) {
        // V1: CHS-sized payload, channel_index = channel_field >> 3.
        (0, 6) => {
            if pos + 12 > data.len() {
                return None;
            }
            if (channel_field & 7) != 4 {
                return None;
            }
            let timecode =
                i32::from_le_bytes([data[pos + 7], data[pos + 8], data[pos + 9], data[pos + 10]]);
            let index = (channel_field >> 3) as usize;
            if index >= state.gc_data[2].len() {
                return None;
            }
            let total_size = state.gc_data[2][index].add_helper;
            if pos + total_size > data.len() {
                return None;
            }
            if data[pos + total_size - 1] != b')' {
                return None;
            }
            let acc = &mut state.gc_data[2][index];
            if timecode > acc.last_timecode {
                acc.last_timecode = timecode;
                acc.data
                    .extend_from_slice(&data[pos + 7..pos + total_size - 1]);
            }
            Some(total_size)
        }
        // V2 long: 16 bytes, a timecode and a 4-byte payload.
        (0, 8) => {
            if pos + 16 > data.len() || data[pos + 15] != b')' {
                return None;
            }
            if let Some(index) = expansion_accum_index(channel_field, state) {
                let timecode = i32::from_le_bytes([
                    data[pos + 7],
                    data[pos + 8],
                    data[pos + 9],
                    data[pos + 10],
                ]);
                let payload = [
                    data[pos + 11],
                    data[pos + 12],
                    data[pos + 13],
                    data[pos + 14],
                ];
                expansion_message(
                    &mut state.gc_data[2][index],
                    ExpansionFragment::V2(timecode, payload),
                    channel_field & EXPANSION_FIELD_EMIT_BIT != 0,
                );
            }
            Some(16)
        }
        // V3 short: 10 bytes, a 2-byte payload and no timecode.
        (1, 2) => {
            if pos + 10 > data.len() || data[pos + 9] != b')' {
                return None;
            }
            if let Some(index) = expansion_accum_index(channel_field, state) {
                expansion_message(
                    &mut state.gc_data[2][index],
                    ExpansionFragment::V3([data[pos + 7], data[pos + 8]]),
                    channel_field & EXPANSION_FIELD_EMIT_BIT != 0,
                );
            }
            Some(10)
        }
        // Unknown variant — return None so the bad-bytes recovery advances
        // one byte at a time. Preserves the "don't silently swallow unknown
        // variants" invariant from the spec.
        _ => None,
    }
}

/// A V2/V3 (c) message's contribution to its channel's pending group.
#[derive(Clone, Copy)]
enum ExpansionFragment {
    /// A V2: its timecode and 4-byte payload.
    V2(i32, [u8; 4]),
    /// A V3: its 2-byte payload (a V3 has no timecode).
    V3([u8; 2]),
}

/// Bit 2 of a V2/V3 channel_field, the "+4" side: a message on such a field
/// completes its channel's pending group.
const EXPANSION_FIELD_EMIT_BIT: u16 = 0x4;

/// The c accumulator of the CHS channel a V2/V3 (c) message's channel_field
/// carries, or None (spec/xrk_format.py:expansion_channel_index, issue #195).
///
/// The field encodes the CHS index as `(channel_field & 0x0FFF) >> 3` and
/// resolves to it if a CHS with that index exists; there is no other
/// condition. A field that does not resolve is ignored entirely. Every
/// registered CHS has a c accumulator with `add_helper = data_size + 12`
/// (`register_chs`); other slots keep the initial 1.
fn expansion_accum_index(channel_field: u16, state: &ParserState) -> Option<usize> {
    let index = ((channel_field & 0x0FFF) >> 3) as usize;
    state.gc_data[2]
        .get(index)
        .filter(|acc| acc.add_helper >= 12)
        .map(|_| index)
}

/// Apply a V2/V3 (c) message to its channel's pending group
/// (spec/xrk_format.py:_expansion_message, issue #196).
///
/// `acc` is the channel's c accumulator, shared with its V1 messages. A V2
/// is retained only if no V2 is pending, a V3 only if no V3 is pending. Then,
/// if the message's field has bit 2 set (`completes`) and a V2 is pending,
/// the group (the V2 payload, then the V3's if one is pending) is emitted
/// and both slots cleared: split into `width`-byte samples s0 .. s(k-1)
/// (none when the byte count is not a multiple of the width), in time order
/// s1 .. s(k-1), s0, sample j at the V2 timecode + j * mms, each appended as
/// a V1-layout row (timecode + sample) if strictly later than the
/// accumulator's last kept time.
fn expansion_message(acc: &mut Accum, fragment: ExpansionFragment, completes: bool) {
    match fragment {
        ExpansionFragment::V2(timecode, payload) => {
            if acc.exp_v2.is_none() {
                acc.exp_v2 = Some((timecode, payload));
            }
        }
        ExpansionFragment::V3(payload) => {
            if acc.exp_v3.is_none() {
                acc.exp_v3 = Some(payload);
            }
        }
    }
    if !completes {
        return;
    }
    let Some((start, v2)) = acc.exp_v2.take() else {
        return;
    };
    let mut group = [0u8; 6];
    group[..4].copy_from_slice(&v2);
    let count = match acc.exp_v3.take() {
        Some(v3) => {
            group[4..].copy_from_slice(&v3);
            6
        }
        None => 4,
    };
    let width = acc.add_helper - 12;
    if width == 0 || count % width != 0 {
        return;
    }
    let k = count / width;
    for j in 0..k {
        let t = start.wrapping_add((j as u32).wrapping_mul(acc.mms) as i32);
        if t > acc.last_timecode {
            acc.last_timecode = t;
            let src = ((j + 1) % k) * width;
            acc.data.extend_from_slice(&t.to_le_bytes());
            acc.data.extend_from_slice(&group[src..src + width]);
        }
    }
}

/// Decode all channels from raw accumulated data.
fn decode_all_channels(
    gc_data: &[Vec<Accum>; 4],
    channels: &HashMap<u16, ChannelInfo>,
    groups: &HashMap<u16, GroupInfo>,
    time_offset: i64,
) -> Result<HashMap<u16, ChannelData>, Error> {
    let mut result = HashMap::new();

    for (&ch_idx, ch_info) in channels {
        let decoder_type = ch_info.chs.decoder_type;
        let ch_name = ch_info.chs.long_name();

        // Skip channels without a known decoder
        let sample_size = if crate::decoders::is_manual_decoder(&ch_name) {
            8 // Manual decoders use 8-byte samples (uint64)
        } else if let Some(size) = crate::decoders::sample_byte_size(decoder_type) {
            size as usize
        } else {
            continue;
        };

        // Skip filtered-out channels
        if ch_name == "StrtRec" || ch_name == "Master Clk" {
            continue;
        }

        let is_manual = crate::decoders::is_manual_decoder(&ch_name);

        // A GRP only says how a G message would be laid out. A logger may
        // declare one and never send a G message, writing each member's
        // samples as S messages instead (MyChron 5S, issue #80), so a member
        // of a group with no G rows is read like any other channel.
        let group_with_rows = ch_info.group_index.filter(|&grp_idx| {
            gc_data[0]
                .get(grp_idx as usize)
                .is_some_and(|acc| !acc.data.is_empty())
        });

        if let Some(grp_idx) = group_with_rows {
            // Channel is part of a group — extract from G message data
            if let Some(grp_info) = groups.get(&grp_idx) {
                let g_idx = grp_idx as usize;
                if g_idx < gc_data[0].len() && !gc_data[0][g_idx].data.is_empty() {
                    let acc = &gc_data[0][g_idx];
                    let stride = acc.add_helper - 3; // subtract opcode overhead
                    if stride == 0 {
                        continue;
                    }
                    let n_rows = acc.data.len() / stride;
                    let grp_offset = ch_info.group_offset.unwrap_or(6);
                    // grp_offset is relative to the stored data (after stripping `(G` opcode):
                    // stored[0..4] = timecode, stored[4..6] = index, stored[6..] = channel data
                    // grp_offset=6 for the first channel = starts at stored byte 6
                    let data_offset_in_stored = grp_offset;

                    let mut timecodes = Vec::with_capacity(n_rows);
                    let mut values =
                        ChannelValues::new(decoder_type, ch_info.chs.is_volts(), is_manual, n_rows);

                    for row in 0..n_rows {
                        let row_start = row * stride;
                        // Timecode at start of each row
                        if row_start + 4 > acc.data.len() {
                            break;
                        }
                        let tc = i32::from_le_bytes([
                            acc.data[row_start],
                            acc.data[row_start + 1],
                            acc.data[row_start + 2],
                            acc.data[row_start + 3],
                        ]);
                        timecodes.push(tc as i64 - time_offset);

                        let sample_start = row_start + data_offset_in_stored;
                        if sample_start + sample_size <= acc.data.len() {
                            let sample_data = &acc.data[sample_start..sample_start + sample_size];
                            if let Some(val) = if is_manual {
                                crate::decoders::decode_manual_gear(sample_data)
                            } else {
                                crate::decoders::decode_sample(decoder_type, sample_data)
                            } {
                                values.push(val);
                            } else {
                                values.push_default();
                            }
                        }
                    }

                    // Apply V conversion (mV -> V)
                    if ch_info.chs.is_volts() {
                        values.apply_mv_to_v();
                    }
                    values.non_finite_to_nan();

                    if !timecodes.is_empty() {
                        let _ = grp_info; // used for validation
                        result.insert(ch_idx, ChannelData { timecodes, values });
                    }
                }
            }
        } else {
            // Non-group channel: try S messages, then c messages, then M messages
            let ch_usize = ch_idx as usize;

            // Check for S/c + M conflict (E)
            let has_sc = (ch_usize < gc_data[1].len() && !gc_data[1][ch_usize].data.is_empty())
                || (ch_usize < gc_data[2].len() && !gc_data[2][ch_usize].data.is_empty());
            let has_m = ch_usize < gc_data[3].len() && !gc_data[3][ch_usize].timecodes.is_empty();
            if has_sc && has_m {
                return Err(Error::InvalidData(format!(
                    "Can't have both S/c and M records for channel {} (index={})",
                    ch_name, ch_usize
                )));
            }

            // Check S messages
            let (view_offset, stride_offset, cat_idx) =
                if ch_usize < gc_data[1].len() && !gc_data[1][ch_usize].data.is_empty() {
                    // S messages: stored = tc(4) + idx(2) + data(N), sample starts at offset 6
                    (6, 3, 1)
                } else if ch_usize < gc_data[2].len() && !gc_data[2][ch_usize].data.is_empty() {
                    // c messages: stored = tc(4) + data(N), sample starts at offset 4
                    (4, 8, 2)
                } else {
                    (0, 0, 255) // sentinel
                };

            if cat_idx < 4 {
                let acc = &gc_data[cat_idx][ch_usize];
                let stride = acc.add_helper - stride_offset;
                if stride == 0 {
                    continue;
                }
                let n_rows = acc.data.len() / stride;

                let mut timecodes = Vec::with_capacity(n_rows);
                let mut values =
                    ChannelValues::new(decoder_type, ch_info.chs.is_volts(), is_manual, n_rows);

                for row in 0..n_rows {
                    let row_start = row * stride;
                    if row_start + 4 > acc.data.len() {
                        break;
                    }
                    let tc = i32::from_le_bytes([
                        acc.data[row_start],
                        acc.data[row_start + 1],
                        acc.data[row_start + 2],
                        acc.data[row_start + 3],
                    ]);
                    timecodes.push(tc as i64 - time_offset);

                    let sample_start = row_start + view_offset;
                    if sample_start + sample_size <= acc.data.len() {
                        let sample_data = &acc.data[sample_start..sample_start + sample_size];
                        if let Some(val) = if is_manual {
                            crate::decoders::decode_manual_gear(sample_data)
                        } else {
                            crate::decoders::decode_sample(decoder_type, sample_data)
                        } {
                            values.push(val);
                        } else {
                            values.push_default();
                        }
                    }
                }

                if ch_info.chs.is_volts() {
                    values.apply_mv_to_v();
                }
                values.non_finite_to_nan();

                if !timecodes.is_empty() {
                    result.insert(ch_idx, ChannelData { timecodes, values });
                }
            } else {
                // M messages
                if ch_usize < gc_data[3].len() && !gc_data[3][ch_usize].timecodes.is_empty() {
                    let acc = &gc_data[3][ch_usize];
                    let n_rows = acc.timecodes.len();

                    let mut timecodes = Vec::with_capacity(n_rows);
                    let mut values =
                        ChannelValues::new(decoder_type, ch_info.chs.is_volts(), is_manual, n_rows);

                    for (i, &tc) in acc.timecodes.iter().enumerate() {
                        timecodes.push(tc as i64 - time_offset);
                        let sample_start = i * sample_size;
                        if sample_start + sample_size <= acc.data.len() {
                            let sample_data = &acc.data[sample_start..sample_start + sample_size];
                            if let Some(val) = if is_manual {
                                crate::decoders::decode_manual_gear(sample_data)
                            } else {
                                crate::decoders::decode_sample(decoder_type, sample_data)
                            } {
                                values.push(val);
                            } else {
                                values.push_default();
                            }
                        }
                    }

                    if ch_info.chs.is_volts() {
                        values.apply_mv_to_v();
                    }
                    values.non_finite_to_nan();

                    if !timecodes.is_empty() {
                        result.insert(ch_idx, ChannelData { timecodes, values });
                    }
                }
            }
        }
    }

    Ok(result)
}

/// Raw parsed lap data: parallel vectors of (lap_num, start_time, end_time, lap_type).
/// Lap nums are normalized to 0-based indexing.
#[derive(Debug)]
struct RawLapData {
    lap_nums: Vec<i32>,
    start_times: Vec<i64>,
    end_times: Vec<i64>,
    lap_types: Vec<String>,
}

/// Parse LAP messages with segment filtering, dedup, gap-fill, 0-based normalization.
///
/// This is the shared core logic used by both `process_laps` (internal `LapInfo`)
/// and `get_processed_laps` (public `ProcessedLap`).
/// Matches _aim_xrk_cy.pyx:_get_laps (LAP message branch).
fn parse_lap_messages(
    header_messages: &HashMap<u32, Vec<HeaderMessage>>,
    time_offset: i64,
) -> Result<RawLapData, Error> {
    let mut lap_nums: Vec<i32> = Vec::new();
    let mut start_times: Vec<i64> = Vec::new();
    let mut end_times: Vec<i64> = Vec::new();
    let mut lap_types: Vec<String> = Vec::new();

    if let Some(lap_msgs) = header_messages.get(&tokens::lap()) {
        for m in lap_msgs {
            let Some(lap) = LapPayload::parse(&m.payload) else {
                continue;
            };

            let end_time = lap.end_time as i64 - time_offset;
            let duration = lap.duration as i64;
            let lap_num = lap.lap_num as i32;

            // Skip non-zero segments
            if lap.segment != 0 {
                continue;
            }

            // Compare with the last lap number we've seen.
            // Using .last() which returns Option — no unwrap needed.
            if let Some(&last_num) = lap_nums.last() {
                if last_num == lap_num {
                    // Duplicate — skip
                    continue;
                } else if last_num + 2 == lap_num {
                    // Gap of 1 — emit inferred lap
                    let inferred_start = end_times.last().copied().unwrap_or(0);
                    lap_nums.push(lap_num - 1);
                    start_times.push(inferred_start);
                    end_times.push(end_time - duration);
                    lap_types.push("full".to_string());
                } else if last_num + 1 != lap_num {
                    // Unexpected gap (> 1 or backwards) (B)
                    return Err(Error::InvalidData(format!(
                        "Lap gap from {} to {}",
                        last_num, lap_num
                    )));
                }
                // last_num + 1 == lap_num: sequential — accept (fall through)
            }
            // else: first lap — accept (fall through)

            lap_nums.push(lap_num);
            start_times.push(end_time - duration);
            end_times.push(end_time);
            lap_types.push("full".to_string());
        }
    }

    // Classify first lap as "out" if it starts at or before time 0
    if !lap_types.is_empty() && start_times[0] <= 0 {
        lap_types[0] = "out".to_string();
    }

    // Normalize to 0-based indexing
    if let Some(&min_lap) = lap_nums.iter().min() {
        for n in &mut lap_nums {
            *n -= min_lap;
        }
    }

    Ok(RawLapData {
        lap_nums,
        start_times,
        end_times,
        lap_types,
    })
}

/// Process LAP messages with segment filtering, dedup, gap-fill, 0-based normalization.
/// Returns internal `LapInfo` structs stored in `ParseResult`.
/// Errors from parse_lap_messages are logged and result in empty laps.
fn process_laps(
    header_messages: &HashMap<u32, Vec<HeaderMessage>>,
    time_offset: i64,
) -> Vec<LapInfo> {
    let raw = match parse_lap_messages(header_messages, time_offset) {
        Ok(r) => r,
        Err(e) => {
            eprintln!("Warning: lap parsing error: {}", e);
            return Vec::new();
        }
    };

    raw.lap_nums
        .iter()
        .enumerate()
        .map(|(i, &n)| LapInfo {
            segment: 0,
            lap_num: n as u16,
            duration: (raw.end_times[i] - raw.start_times[i]) as u32,
            end_time: raw.end_times[i] as u32,
        })
        .collect()
}

/// One row of the lap table, as built from LAP messages here and finished
/// (GPS in-lap classification, GPS fallback detection) by `libxrk_gps`.
pub use libxrk_gps::Lap as ProcessedLap;

/// Get processed laps from ParseResult (with proper start/end times).
/// Map channel index -> user-facing channel name.
///
/// A CHS table may define the same long_name at several channel indices,
/// each a genuinely distinct channel with its own source_channel_id and
/// data stream. Following the official AIM DLL's convention, the first
/// occurrence keeps the plain name and the k-th occurrence (k >= 2) is
/// exposed as `"<name> dup <k>"` (observed on the issue84 fixture:
/// `Right_Btn_4_led dup 2`). Numbering follows ascending channel index
/// over ALL CHS entries, whether or not they carry data, matching the
/// DLL. Mirrors `channel_display_names()` in spec/xrk_format.py and the
/// Cython backend's rename pass.
///
/// `reserved` holds names already claimed outside the CHS table, counted
/// as occurrence 1: callers pass the 12 synthesized GPS channel names
/// when the file carries GPS data, so a CHS channel colliding with e.g.
/// `GPS_InlineAcc` (observed on SFJ/86) becomes `"GPS_InlineAcc dup 2"`
/// while the synthesized channel keeps its canonical name.
pub fn channel_display_names(
    channels: &HashMap<u16, ChannelInfo>,
    reserved: &[&str],
) -> HashMap<u16, String> {
    let mut idxs: Vec<u16> = channels.keys().copied().collect();
    idxs.sort_unstable();
    let mut seen: HashMap<String, u32> = HashMap::new();
    for name in reserved {
        seen.insert((*name).to_string(), 1);
    }
    let mut out = HashMap::new();
    for idx in idxs {
        let base = channels[&idx].chs.long_name();
        let k = seen
            .entry(base.clone())
            .and_modify(|k| *k += 1)
            .or_insert(1);
        let name = if *k > 1 {
            format!("{} dup {}", base, k)
        } else {
            base
        };
        out.insert(idx, name);
    }
    out
}

pub fn get_processed_laps(result: &ParseResult) -> Result<Vec<ProcessedLap>, Error> {
    let raw = parse_lap_messages(&result.header_messages, result.time_offset)?;

    Ok(raw
        .lap_nums
        .iter()
        .enumerate()
        .map(|(i, &n)| ProcessedLap {
            num: n,
            start_time: raw.start_times[i],
            end_time: raw.end_times[i],
            lap_type: raw.lap_types[i].clone(),
        })
        .collect())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::messages::{tokdec, HeaderMessage};
    use std::collections::HashMap;

    // ── Header message frame builder ───────────────────────────────────

    /// Build a valid header message frame with correct checksum and framing.
    fn make_header_frame(token_str: &str, version: u8, payload: &[u8]) -> Vec<u8> {
        let wire_token = tokdec(token_str);
        // Pad 3-char tokens with space
        let wire_token = if token_str.len() == 3 {
            wire_token | (0x20 << 24)
        } else {
            wire_token
        };
        let payload_len = payload.len() as i32;
        let checksum: u16 = payload
            .iter()
            .fold(0u16, |acc, &b| acc.wrapping_add(b as u16));

        let mut frame = Vec::new();
        frame.push(0x3C); // '<'
        frame.push(0x68); // 'h'
        frame.extend_from_slice(&wire_token.to_le_bytes());
        frame.extend_from_slice(&payload_len.to_le_bytes());
        frame.push(version);
        frame.push(0x3E); // '>'
        frame.extend_from_slice(payload);
        frame.push(0x3C); // '<'
        frame.extend_from_slice(&wire_token.to_le_bytes());
        frame.extend_from_slice(&checksum.to_le_bytes());
        frame.push(0x3E); // '>'
        frame
    }

    // ── CHS payload builder ────────────────────────────────────────────

    /// Build a 112-byte CHS payload with the given properties.
    fn make_chs_bytes(
        index: u16,
        short_name: &str,
        long_name: &str,
        decoder_type: u8,
        data_size: u8,
        unit_type_byte: u8,
        sample_period_us: u32,
    ) -> Vec<u8> {
        let mut data = vec![0u8; 112];
        data[0..2].copy_from_slice(&index.to_le_bytes());
        data[12] = unit_type_byte;
        data[20] = decoder_type;
        // short_name at [24:32]
        for (i, b) in short_name.bytes().enumerate() {
            if i < 8 {
                data[24 + i] = b;
            }
        }
        // long_name at [32:56]
        for (i, b) in long_name.bytes().enumerate() {
            if i < 24 {
                data[32 + i] = b;
            }
        }
        data[64..68].copy_from_slice(&sample_period_us.to_le_bytes());
        data[72] = data_size;
        data
    }

    // ── LAP payload builder ────────────────────────────────────────────

    /// Build a 20-byte LAP payload.
    fn make_lap_payload(segment: u8, lap_num: u16, duration: u32, end_time: u32) -> Vec<u8> {
        let mut data = vec![0u8; 20];
        data[1] = segment;
        data[2..4].copy_from_slice(&lap_num.to_le_bytes());
        data[4..8].copy_from_slice(&duration.to_le_bytes());
        data[16..20].copy_from_slice(&end_time.to_le_bytes());
        data
    }

    // ── S message builder ──────────────────────────────────────────────

    /// Build an S data message: (S + timecode(4) + index(2) + data(N) + )
    fn make_s_message(timecode: i32, index: u16, sample_data: &[u8]) -> Vec<u8> {
        let mut msg = Vec::new();
        msg.push(b'(');
        msg.push(b'S');
        msg.extend_from_slice(&timecode.to_le_bytes());
        msg.extend_from_slice(&index.to_le_bytes());
        msg.extend_from_slice(sample_data);
        msg.push(b')');
        msg
    }

    // ── M message builder ──────────────────────────────────────────────

    /// Build an M data message: (M + timecode(4) + index(2) + count(2) + data(N*count) + )
    fn make_m_message(timecode: i32, index: u16, count: u16, samples: &[u8]) -> Vec<u8> {
        let mut msg = Vec::new();
        msg.push(b'(');
        msg.push(b'M');
        msg.extend_from_slice(&timecode.to_le_bytes());
        msg.extend_from_slice(&index.to_le_bytes());
        msg.extend_from_slice(&count.to_le_bytes());
        msg.extend_from_slice(samples);
        msg.push(b')');
        msg
    }

    // ── c message builder ──────────────────────────────────────────────

    /// Build a c (expansion) message:
    /// (c + unk1(1) + channel_field(2) + unk3(1) + unk4(1) + timecode(4) + data(N) + )
    fn make_c_message(index: u16, timecode: i32, sample_data: &[u8]) -> Vec<u8> {
        let channel_field = (index << 3) | 4; // lower 3 bits = 0b100
        let mut msg = Vec::new();
        msg.push(b'(');
        msg.push(b'c');
        msg.push(0); // unk1
        msg.extend_from_slice(&channel_field.to_le_bytes());
        msg.push(0x84); // unk3
        msg.push(6); // unk4
        msg.extend_from_slice(&timecode.to_le_bytes());
        msg.extend_from_slice(sample_data);
        msg.push(b')');
        msg
    }

    /// Build a c message with custom field values for validation testing.
    fn make_c_message_raw(
        unk1: u8,
        channel_field: u16,
        unk3: u8,
        unk4: u8,
        timecode: i32,
        sample_data: &[u8],
    ) -> Vec<u8> {
        let mut msg = Vec::new();
        msg.push(b'(');
        msg.push(b'c');
        msg.push(unk1);
        msg.extend_from_slice(&channel_field.to_le_bytes());
        msg.push(unk3);
        msg.push(unk4);
        msg.extend_from_slice(&timecode.to_le_bytes());
        msg.extend_from_slice(sample_data);
        msg.push(b')');
        msg
    }

    // ── GRP payload builder ────────────────────────────────────────────

    fn make_grp_payload(index: u16, channel_indices: &[u16]) -> Vec<u8> {
        let mut data = Vec::new();
        data.extend_from_slice(&index.to_le_bytes());
        data.extend_from_slice(&(channel_indices.len() as u16).to_le_bytes());
        for &ch in channel_indices {
            data.extend_from_slice(&ch.to_le_bytes());
        }
        data
    }

    // ── Build a complete XRK stream from components ────────────────────

    /// Build a minimal XRK stream: CHS header(s) + data messages.
    fn build_xrk_stream(headers: &[Vec<u8>], data_msgs: &[Vec<u8>]) -> Vec<u8> {
        let mut stream = Vec::new();
        for h in headers {
            stream.extend_from_slice(h);
        }
        for d in data_msgs {
            stream.extend_from_slice(d);
        }
        stream
    }

    // ═══════════════════════════════════════════════════════════════════
    // Tests
    // ═══════════════════════════════════════════════════════════════════

    // ── Unparsed runs: fragments cut by header records vs. bad bytes ───

    fn rpm_chs_frame() -> Vec<u8> {
        make_header_frame(
            "CHS",
            0,
            &make_chs_bytes(0, "RPM", "Engine RPM", 0, 4, 15, 0),
        )
    }

    fn trailer_frame() -> Vec<u8> {
        make_header_frame("RCR", 0, b"CMD\0")
    }

    #[test]
    fn test_message_head_cut_by_trailer_is_a_fragment() {
        // Recording stopped mid-message; the trailer follows the partial S message.
        let full = make_s_message(1000, 0, &5000i32.to_le_bytes());
        let partial = full[..5].to_vec();
        let stream = build_xrk_stream(&[rpm_chs_frame()], &[full, partial, trailer_frame()]);
        let result = parse_xrk(&stream, None).unwrap();
        assert_eq!(result.fragments, 1);
        assert!(result.unparsed_runs.is_empty());
        assert_eq!(result.channel_data[&0].timecodes.len(), 1);
    }

    #[test]
    fn test_message_head_cut_by_end_of_stream_is_a_fragment() {
        let full = make_s_message(1000, 0, &5000i32.to_le_bytes());
        let partial = full[..2].to_vec(); // just "(S"
        let stream = build_xrk_stream(&[rpm_chs_frame()], &[full, partial]);
        let result = parse_xrk(&stream, None).unwrap();
        assert_eq!(result.fragments, 1);
        assert!(result.unparsed_runs.is_empty());
    }

    #[test]
    fn test_lone_opcode_byte_before_trailer_is_a_fragment() {
        let s_msg = make_s_message(1000, 0, &5000i32.to_le_bytes());
        let stream = build_xrk_stream(&[rpm_chs_frame()], &[s_msg, vec![b'('], trailer_frame()]);
        let result = parse_xrk(&stream, None).unwrap();
        assert_eq!(result.fragments, 1);
        assert!(result.unparsed_runs.is_empty());
    }

    #[test]
    fn test_header_record_cut_by_trailer_is_a_fragment() {
        // A GPS record whose payload is cut short by the trailer: the frame
        // declares 56 payload bytes but only 20 were written.
        let gps = make_header_frame("GPS", 1, &[0x11u8; 56]);
        let truncated = gps[..12 + 20].to_vec();
        let s_msg = make_s_message(1000, 0, &5000i32.to_le_bytes());
        let stream = build_xrk_stream(&[rpm_chs_frame()], &[s_msg, truncated, trailer_frame()]);
        let result = parse_xrk(&stream, None).unwrap();
        assert_eq!(result.fragments, 1);
        assert!(result.unparsed_runs.is_empty());
    }

    #[test]
    fn test_message_tail_after_header_record_is_a_fragment() {
        // The header record overwrote the head of the first S message.
        let full = make_s_message(1000, 0, &5000i32.to_le_bytes());
        let tail = full[full.len() - 4..].to_vec(); // "...xx xx xx )"
        let next = make_s_message(1100, 0, &5100i32.to_le_bytes());
        let stream = build_xrk_stream(&[rpm_chs_frame(), trailer_frame()], &[tail, next]);
        let result = parse_xrk(&stream, None).unwrap();
        assert_eq!(result.fragments, 1);
        assert!(result.unparsed_runs.is_empty());
        assert_eq!(result.channel_data[&0].timecodes.len(), 1);
    }

    #[test]
    fn test_message_tail_after_sample_message_is_a_fragment() {
        // Mid-stream, a sample message was written over the head of the next one.
        let a = make_s_message(1000, 0, &5000i32.to_le_bytes());
        let cut = make_s_message(1050, 0, &5050i32.to_le_bytes());
        let tail = cut[cut.len() - 3..].to_vec();
        let b = make_s_message(1100, 0, &5100i32.to_le_bytes());
        let stream = build_xrk_stream(&[rpm_chs_frame()], &[a, tail, b]);
        let result = parse_xrk(&stream, None).unwrap();
        assert_eq!(result.fragments, 1);
        assert!(result.unparsed_runs.is_empty());
        assert_eq!(result.channel_data[&0].timecodes.len(), 2);
    }

    #[test]
    fn test_header_record_tail_is_a_fragment() {
        // The ODO record closing the header block overwrote the head of the
        // first GPS record; its payload and "<GPS..>" footer remain.
        let gps = make_header_frame("GPS", 1, &[0x11u8; 56]);
        let tail = gps[9..].to_vec();
        let s_msg = make_s_message(1000, 0, &5000i32.to_le_bytes());
        let stream = build_xrk_stream(&[rpm_chs_frame(), trailer_frame()], &[tail, s_msg]);
        let result = parse_xrk(&stream, None).unwrap();
        assert_eq!(result.fragments, 1);
        assert!(result.unparsed_runs.is_empty());
    }

    #[test]
    fn test_stray_bytes_between_sample_messages_are_reported() {
        // Three bytes that neither start nor end a message: unexplained.
        let a = make_s_message(1000, 0, &5000i32.to_le_bytes());
        let b = make_s_message(1100, 0, &5100i32.to_le_bytes());
        let stray = vec![0xa4, 0x4d, 0x2a];
        let stream = build_xrk_stream(&[rpm_chs_frame()], &[a.clone(), stray, b]);
        let result = parse_xrk(&stream, None).unwrap();
        assert_eq!(result.fragments, 0);
        assert_eq!(
            result.unparsed_runs,
            vec![(rpm_chs_frame().len() + a.len(), 3)]
        );
    }

    #[test]
    fn test_unparseable_complete_message_is_reported() {
        // A framed "(S ... )" message the parser cannot interpret — here for a
        // channel index with no CHS, the shape of an unhandled variant (#77).
        // It starts and ends like a message, so it is neither fragment kind.
        let a = make_s_message(1000, 0, &5000i32.to_le_bytes());
        let unknown = make_s_message(1050, 7, &[0x39, 0x55]);
        let b = make_s_message(1100, 0, &5100i32.to_le_bytes());
        let stream = build_xrk_stream(&[rpm_chs_frame()], &[a.clone(), unknown.clone(), b]);
        let result = parse_xrk(&stream, None).unwrap();
        assert_eq!(result.fragments, 0);
        assert_eq!(
            result.unparsed_runs,
            vec![(rpm_chs_frame().len() + a.len(), unknown.len())]
        );
    }

    #[test]
    fn test_message_head_before_sample_message_is_reported() {
        // A partial message followed by another sample message, not a header
        // record: nothing cut it, so it is reported.
        let full = make_s_message(1000, 0, &5000i32.to_le_bytes());
        let partial = full[..5].to_vec();
        let next = make_s_message(1100, 0, &5100i32.to_le_bytes());
        let stream = build_xrk_stream(&[rpm_chs_frame()], &[partial, next]);
        let result = parse_xrk(&stream, None).unwrap();
        assert_eq!(result.fragments, 0);
        assert_eq!(result.unparsed_runs.len(), 1);
    }

    // ── parse_xrk: basic tests ─────────────────────────────────────────

    #[test]
    fn test_parse_xrk_empty() {
        let result = parse_xrk(&[], None);
        assert!(result.is_ok());
        let r = result.unwrap();
        assert!(r.channels.is_empty());
        assert!(r.channel_data.is_empty());
    }

    #[test]
    fn test_parse_xrk_single_chs_no_data() {
        let chs_bytes = make_chs_bytes(0, "RPM", "Engine RPM", 0, 4, 15, 0);
        let frame = make_header_frame("CHS", 0, &chs_bytes);
        let result = parse_xrk(&frame, None).unwrap();
        assert_eq!(result.channels.len(), 1);
        assert!(result.channels.contains_key(&0));
        assert!(result.channel_data.is_empty());
    }

    #[test]
    fn test_parse_xrk_s_message_produces_channel_data() {
        // decoder_type=0 → i32, byte_size=4
        let chs_bytes = make_chs_bytes(0, "RPM", "Engine RPM", 0, 4, 15, 0);
        let chs_frame = make_header_frame("CHS", 0, &chs_bytes);
        let sample = 5000i32.to_le_bytes();
        let s_msg = make_s_message(1000, 0, &sample);
        let stream = build_xrk_stream(&[chs_frame], &[s_msg]);
        let result = parse_xrk(&stream, None).unwrap();
        assert!(result.channel_data.contains_key(&0));
        let ch = &result.channel_data[&0];
        assert_eq!(ch.timecodes.len(), 1);
        match &ch.values {
            ChannelValues::Int32(v) => {
                assert_eq!(v.len(), 1);
                assert_eq!(v[0], 5000);
            }
            other => panic!("expected Int32, got {:?}", std::mem::discriminant(other)),
        }
    }

    #[test]
    fn test_parse_xrk_multiple_s_messages() {
        let chs_bytes = make_chs_bytes(0, "RPM", "Engine RPM", 0, 4, 15, 0);
        let chs_frame = make_header_frame("CHS", 0, &chs_bytes);
        let s1 = make_s_message(1000, 0, &1000i32.to_le_bytes());
        let s2 = make_s_message(2000, 0, &2000i32.to_le_bytes());
        let s3 = make_s_message(3000, 0, &3000i32.to_le_bytes());
        let stream = build_xrk_stream(&[chs_frame], &[s1, s2, s3]);
        let result = parse_xrk(&stream, None).unwrap();
        let ch = &result.channel_data[&0];
        assert_eq!(ch.timecodes.len(), 3);
        match &ch.values {
            ChannelValues::Int32(v) => assert_eq!(v, &[1000, 2000, 3000]),
            _ => panic!("expected Int32"),
        }
    }

    #[test]
    fn test_parse_xrk_s_message_timecode_dedup() {
        // Two S messages with the same timecode: only the first should be accepted
        let chs_bytes = make_chs_bytes(0, "RPM", "Engine RPM", 0, 4, 15, 0);
        let chs_frame = make_header_frame("CHS", 0, &chs_bytes);
        let s1 = make_s_message(1000, 0, &100i32.to_le_bytes());
        let s2 = make_s_message(1000, 0, &200i32.to_le_bytes()); // dupe timecode
        let s3 = make_s_message(2000, 0, &300i32.to_le_bytes());
        let stream = build_xrk_stream(&[chs_frame], &[s1, s2, s3]);
        let result = parse_xrk(&stream, None).unwrap();
        let ch = &result.channel_data[&0];
        assert_eq!(ch.timecodes.len(), 2);
    }

    #[test]
    fn test_parse_xrk_m_message_produces_channel_data() {
        // decoder_type=1 → u16, byte_size=2; mms from sample_period_us
        let chs_bytes = make_chs_bytes(0, "TPS", "TPS", 1, 2, 1, 10_000);
        let chs_frame = make_header_frame("CHS", 0, &chs_bytes);
        // 3 samples of u16, each 2 bytes
        let mut samples = Vec::new();
        samples.extend_from_slice(&100u16.to_le_bytes());
        samples.extend_from_slice(&200u16.to_le_bytes());
        samples.extend_from_slice(&300u16.to_le_bytes());
        let m_msg = make_m_message(1000, 0, 3, &samples);
        let stream = build_xrk_stream(&[chs_frame], &[m_msg]);
        let result = parse_xrk(&stream, None).unwrap();
        let ch = &result.channel_data[&0];
        // 3 samples at mms=10: timecodes should be 1000, 1010, 1020 (relative)
        assert_eq!(ch.timecodes.len(), 3);
        match &ch.values {
            ChannelValues::UInt16(v) => assert_eq!(v, &[100, 200, 300]),
            _ => panic!("expected UInt16"),
        }
    }

    #[test]
    fn test_parse_xrk_c_message_produces_channel_data() {
        let chs_bytes = make_chs_bytes(0, "EGT", "Exhaust Gas", 0, 4, 17, 0);
        let chs_frame = make_header_frame("CHS", 0, &chs_bytes);
        let c_msg = make_c_message(0, 1000, &500i32.to_le_bytes());
        let stream = build_xrk_stream(&[chs_frame], &[c_msg]);
        let result = parse_xrk(&stream, None).unwrap();
        let ch = &result.channel_data[&0];
        assert_eq!(ch.timecodes.len(), 1);
        match &ch.values {
            ChannelValues::Int32(v) => assert_eq!(v[0], 500),
            _ => panic!("expected Int32"),
        }
    }

    #[test]
    fn test_parse_xrk_float32_decoder() {
        // decoder_type=6 → f32
        let chs_bytes = make_chs_bytes(0, "TEMP", "Temperature", 6, 4, 17, 0);
        let chs_frame = make_header_frame("CHS", 0, &chs_bytes);
        let sample = 98.6f32.to_le_bytes();
        let s_msg = make_s_message(1000, 0, &sample);
        let stream = build_xrk_stream(&[chs_frame], &[s_msg]);
        let result = parse_xrk(&stream, None).unwrap();
        let ch = &result.channel_data[&0];
        match &ch.values {
            ChannelValues::Float32(v) => assert!((v[0] - 98.6).abs() < 0.1),
            _ => panic!("expected Float32"),
        }
    }

    #[test]
    fn test_parse_xrk_multiple_channels() {
        let chs0 = make_chs_bytes(0, "RPM", "Engine RPM", 0, 4, 15, 0);
        let chs1 = make_chs_bytes(1, "TPS", "Throttle", 0, 4, 1, 0);
        let f0 = make_header_frame("CHS", 0, &chs0);
        let f1 = make_header_frame("CHS", 0, &chs1);
        let s0 = make_s_message(1000, 0, &5000i32.to_le_bytes());
        let s1 = make_s_message(1000, 1, &50i32.to_le_bytes());
        let stream = build_xrk_stream(&[f0, f1], &[s0, s1]);
        let result = parse_xrk(&stream, None).unwrap();
        assert_eq!(result.channels.len(), 2);
        assert!(result.channel_data.contains_key(&0));
        assert!(result.channel_data.contains_key(&1));
    }

    // ── G (group) messages ─────────────────────────────────────────────

    #[test]
    fn test_parse_xrk_group_message() {
        // Create two channels in a group
        let chs0 = make_chs_bytes(0, "RPM", "Engine RPM", 0, 4, 15, 0);
        let chs1 = make_chs_bytes(1, "TPS", "Throttle", 0, 4, 1, 0);
        let f0 = make_header_frame("CHS", 0, &chs0);
        let f1 = make_header_frame("CHS", 0, &chs1);
        let grp_payload = make_grp_payload(0, &[0, 1]);
        let f_grp = make_header_frame("GRP", 0, &grp_payload);

        // G message: (G + timecode(4) + index(2) + ch0_data(4) + ch1_data(4) + )
        let mut g_msg = Vec::new();
        g_msg.push(b'(');
        g_msg.push(b'G');
        g_msg.extend_from_slice(&1000i32.to_le_bytes()); // timecode
        g_msg.extend_from_slice(&0u16.to_le_bytes()); // group index
        g_msg.extend_from_slice(&5000i32.to_le_bytes()); // ch0 value
        g_msg.extend_from_slice(&50i32.to_le_bytes()); // ch1 value
        g_msg.push(b')');

        let stream = build_xrk_stream(&[f0, f1, f_grp], &[g_msg]);
        let result = parse_xrk(&stream, None).unwrap();
        assert!(result.channel_data.contains_key(&0));
        assert!(result.channel_data.contains_key(&1));
        match &result.channel_data[&0].values {
            ChannelValues::Int32(v) => assert_eq!(v[0], 5000),
            _ => panic!("expected Int32 for RPM"),
        }
        match &result.channel_data[&1].values {
            ChannelValues::Int32(v) => assert_eq!(v[0], 50),
            _ => panic!("expected Int32 for TPS"),
        }
    }

    #[test]
    fn test_group_without_g_messages_reads_members_from_s_messages() {
        // Issue #80 (MyChron 5S): the one GRP lists channels no CHS defines
        // and no G message is ever sent; every member's samples arrive as S
        // messages. The members must not be dropped.
        let chs0 = make_chs_bytes(0, "RPM", "Engine RPM", 0, 4, 15, 0);
        let chs1 = make_chs_bytes(1, "TPS", "Throttle", 0, 4, 1, 0);
        let f0 = make_header_frame("CHS", 0, &chs0);
        let f1 = make_header_frame("CHS", 0, &chs1);
        let f_grp = make_header_frame("GRP", 0, &make_grp_payload(1, &[0, 1, 2, 3, 4000]));
        let s0 = make_s_message(1000, 0, &5000i32.to_le_bytes());
        let s1 = make_s_message(1000, 1, &50i32.to_le_bytes());
        let s2 = make_s_message(1020, 0, &5100i32.to_le_bytes());

        let stream = build_xrk_stream(&[f0, f1, f_grp], &[s0, s1, s2]);
        let result = parse_xrk(&stream, None).unwrap();
        assert_eq!(result.channels[&0].group_index, Some(1));
        match &result.channel_data[&0].values {
            ChannelValues::Int32(v) => assert_eq!(v, &[5000, 5100]),
            _ => panic!("expected Int32 for RPM"),
        }
        match &result.channel_data[&1].values {
            ChannelValues::Int32(v) => assert_eq!(v, &[50]),
            _ => panic!("expected Int32 for TPS"),
        }
    }

    // ── c-message field validation (C) ─────────────────────────────────

    #[test]
    fn test_c_message_valid_fields_accepted() {
        let chs_bytes = make_chs_bytes(0, "EGT", "Exhaust Gas", 0, 4, 17, 0);
        let chs_frame = make_header_frame("CHS", 0, &chs_bytes);
        let c_msg = make_c_message(0, 1000, &100i32.to_le_bytes());
        let stream = build_xrk_stream(&[chs_frame], &[c_msg]);
        let result = parse_xrk(&stream, None).unwrap();
        assert!(result.channel_data.contains_key(&0));
    }

    #[test]
    fn test_c_message_invalid_unk1_rejected() {
        let chs_bytes = make_chs_bytes(0, "EGT", "Exhaust Gas", 0, 4, 17, 0);
        let chs_frame = make_header_frame("CHS", 0, &chs_bytes);
        let c_msg = make_c_message_raw(1, 4, 0x84, 6, 1000, &100i32.to_le_bytes());
        let stream = build_xrk_stream(&[chs_frame], &[c_msg]);
        let result = parse_xrk(&stream, None).unwrap();
        // Invalid c-message should be skipped, no channel data
        assert!(!result.channel_data.contains_key(&0));
    }

    #[test]
    fn test_c_message_invalid_channel_low_bits_rejected() {
        let chs_bytes = make_chs_bytes(0, "EGT", "Exhaust Gas", 0, 4, 17, 0);
        let chs_frame = make_header_frame("CHS", 0, &chs_bytes);
        // channel_field lower 3 bits = 5 instead of 4
        let c_msg = make_c_message_raw(0, 5, 0x84, 6, 1000, &100i32.to_le_bytes());
        let stream = build_xrk_stream(&[chs_frame], &[c_msg]);
        let result = parse_xrk(&stream, None).unwrap();
        assert!(!result.channel_data.contains_key(&0));
    }

    #[test]
    fn test_c_message_invalid_unk3_rejected() {
        let chs_bytes = make_chs_bytes(0, "EGT", "Exhaust Gas", 0, 4, 17, 0);
        let chs_frame = make_header_frame("CHS", 0, &chs_bytes);
        let c_msg = make_c_message_raw(0, 4, 0x85, 6, 1000, &100i32.to_le_bytes());
        let stream = build_xrk_stream(&[chs_frame], &[c_msg]);
        let result = parse_xrk(&stream, None).unwrap();
        assert!(!result.channel_data.contains_key(&0));
    }

    #[test]
    fn test_c_message_invalid_unk4_rejected() {
        let chs_bytes = make_chs_bytes(0, "EGT", "Exhaust Gas", 0, 4, 17, 0);
        let chs_frame = make_header_frame("CHS", 0, &chs_bytes);
        let c_msg = make_c_message_raw(0, 4, 0x84, 7, 1000, &100i32.to_le_bytes());
        let stream = build_xrk_stream(&[chs_frame], &[c_msg]);
        let result = parse_xrk(&stream, None).unwrap();
        assert!(!result.channel_data.contains_key(&0));
    }

    // ── LAP message tests (B) ──────────────────────────────────────────

    fn make_lap_header_messages(laps: &[(u8, u16, u32, u32)]) -> HashMap<u32, Vec<HeaderMessage>> {
        let mut map = HashMap::new();
        let lap_token = tokens::lap();
        let msgs: Vec<HeaderMessage> = laps
            .iter()
            .map(|&(segment, lap_num, duration, end_time)| {
                let payload = make_lap_payload(segment, lap_num, duration, end_time);
                HeaderMessage {
                    token: lap_token,
                    version: 0,
                    payload,
                }
            })
            .collect();
        map.insert(lap_token, msgs);
        map
    }

    #[test]
    fn test_lap_sequential_ok() {
        // Three sequential laps: 1, 2, 3
        let msgs = make_lap_header_messages(&[
            (0, 1, 60000, 60000),  // lap 1: 0-60s
            (0, 2, 55000, 115000), // lap 2: 60s-115s
            (0, 3, 58000, 173000), // lap 3: 115s-173s
        ]);
        let raw = parse_lap_messages(&msgs, 0).unwrap();
        assert_eq!(raw.lap_nums.len(), 3);
        // Should be 0-based: [0, 1, 2]
        assert_eq!(raw.lap_nums, vec![0, 1, 2]);
    }

    #[test]
    fn test_lap_gap_of_one_fills() {
        // Laps 1, 3 (gap of 1) — should infer lap 2
        let msgs = make_lap_header_messages(&[
            (0, 1, 60000, 60000),  // lap 1
            (0, 3, 55000, 170000), // lap 3 (gap from 1 to 3 = gap of 1)
        ]);
        let raw = parse_lap_messages(&msgs, 0).unwrap();
        assert_eq!(raw.lap_nums.len(), 3);
        assert_eq!(raw.lap_nums, vec![0, 1, 2]);
    }

    #[test]
    fn test_lap_gap_too_large_returns_error() {
        // Laps 1, 4 — gap of 2, should error
        let msgs = make_lap_header_messages(&[(0, 1, 60000, 60000), (0, 4, 55000, 230000)]);
        let result = parse_lap_messages(&msgs, 0);
        assert!(result.is_err());
        let err = result.unwrap_err().to_string();
        assert!(err.contains("Lap gap"), "error was: {}", err);
    }

    #[test]
    fn test_lap_duplicate_skipped() {
        // Duplicate lap numbers are skipped
        let msgs = make_lap_header_messages(&[
            (0, 1, 60000, 60000),
            (0, 1, 60000, 60000), // duplicate
            (0, 2, 55000, 115000),
        ]);
        let raw = parse_lap_messages(&msgs, 0).unwrap();
        assert_eq!(raw.lap_nums.len(), 2);
    }

    #[test]
    fn test_lap_nonzero_segment_skipped() {
        // Non-zero segments are filtered out
        let msgs = make_lap_header_messages(&[
            (0, 1, 60000, 60000),
            (1, 1, 30000, 30000), // segment 1 — skipped
            (0, 2, 55000, 115000),
        ]);
        let raw = parse_lap_messages(&msgs, 0).unwrap();
        assert_eq!(raw.lap_nums.len(), 2);
    }

    #[test]
    fn test_lap_no_messages() {
        let msgs: HashMap<u32, Vec<HeaderMessage>> = HashMap::new();
        let raw = parse_lap_messages(&msgs, 0).unwrap();
        assert!(raw.lap_nums.is_empty());
    }

    #[test]
    fn test_lap_time_offset_applied() {
        let msgs = make_lap_header_messages(&[(0, 1, 60000, 160000)]);
        let raw = parse_lap_messages(&msgs, 100000).unwrap();
        // end_time = 160000 - 100000 = 60000
        assert_eq!(raw.end_times[0], 60000);
        // start_time = end_time - duration = 60000 - 60000 = 0
        assert_eq!(raw.start_times[0], 0);
    }

    // ── CHS duplicate name check (D) ───────────────────────────────────

    #[test]
    fn test_register_chs_duplicate_same_name_ok() {
        // Re-registering with the same name should not cause issues
        let chs_bytes = make_chs_bytes(0, "RPM", "Engine RPM", 0, 4, 15, 0);
        let f1 = make_header_frame("CHS", 0, &chs_bytes);
        let f2 = make_header_frame("CHS", 0, &chs_bytes); // duplicate, same name
        let s_msg = make_s_message(1000, 0, &5000i32.to_le_bytes());
        let stream = build_xrk_stream(&[f1, f2], &[s_msg]);
        let result = parse_xrk(&stream, None).unwrap();
        assert_eq!(result.channels.len(), 1);
        assert!(result.channel_data.contains_key(&0));
    }

    #[test]
    fn test_register_chs_redefinition_last_name_wins() {
        // A later re-definition at the same index wins on names (matching
        // the AIM DLL, which exposes the renamed channel with the full
        // data stream); the data itself is unaffected.
        let chs1 = make_chs_bytes(0, "RPM", "Engine RPM", 0, 4, 15, 0);
        let chs2 = make_chs_bytes(0, "SPD", "Speed", 0, 4, 16, 0);
        let f1 = make_header_frame("CHS", 0, &chs1);
        let f2 = make_header_frame("CHS", 0, &chs2);
        let s_msg = make_s_message(1000, 0, &5000i32.to_le_bytes());
        let stream = build_xrk_stream(&[f1, f2], &[s_msg]);
        let result = parse_xrk(&stream, None).unwrap();
        assert_eq!(result.channels[&0].chs.long_name(), "Speed");
        assert!(result.channel_data.contains_key(&0));
    }

    // ── V-unit conversion ──────────────────────────────────────────────

    #[test]
    fn test_parse_xrk_v_unit_conversion() {
        // unit_type_byte=0x95 (0x80|21) → calibrated mV → V → divide by 1000
        // decoder_type=0 → i32 → Float64 for V conversion
        let chs_bytes = make_chs_bytes(0, "BATT", "Battery", 0, 4, 0x95, 0);
        let chs_frame = make_header_frame("CHS", 0, &chs_bytes);
        let sample = 12500i32.to_le_bytes(); // 12500 mV = 12.5 V
        let s_msg = make_s_message(1000, 0, &sample);
        let stream = build_xrk_stream(&[chs_frame], &[s_msg]);
        let result = parse_xrk(&stream, None).unwrap();
        let ch = &result.channel_data[&0];
        match &ch.values {
            ChannelValues::Float64(v) => {
                assert!((v[0] - 12.5).abs() < 0.001);
            }
            _ => panic!("expected Float64 for V-converted int channel"),
        }
    }

    // ── ChannelValues type selection ───────────────────────────────────

    #[test]
    fn test_channel_values_type_selection() {
        // Normal int32 decoder
        let v = ChannelValues::new(0, false, false, 10);
        assert!(matches!(v, ChannelValues::Int32(_)));

        // uint16 decoder
        let v = ChannelValues::new(1, false, false, 10);
        assert!(matches!(v, ChannelValues::UInt16(_)));

        // float32 decoder
        let v = ChannelValues::new(6, false, false, 10);
        assert!(matches!(v, ChannelValues::Float32(_)));

        // uint8 decoder
        let v = ChannelValues::new(13, false, false, 10);
        assert!(matches!(v, ChannelValues::UInt8(_)));

        // Manual gear → UInt32
        let v = ChannelValues::new(0, false, true, 10);
        assert!(matches!(v, ChannelValues::UInt32(_)));

        // V unit + int decoder → Float64
        let v = ChannelValues::new(0, true, false, 10);
        assert!(matches!(v, ChannelValues::Float64(_)));

        // V unit + float decoder → Float32
        let v = ChannelValues::new(6, true, false, 10);
        assert!(matches!(v, ChannelValues::Float32(_)));

        // float16 decoder stays Float16 ...
        let v = ChannelValues::new(20, false, false, 10);
        assert!(matches!(v, ChannelValues::Float16(_)));

        // ... except in volts: mV/1000 is not a float16
        let v = ChannelValues::new(20, true, false, 10);
        assert!(matches!(v, ChannelValues::Float32(_)));
    }

    #[test]
    fn test_float16_channel_values() {
        use crate::decoders::{decode_sample, SampleValue};
        let sample = |bits: u16| decode_sample(20, &bits.to_le_bytes()).unwrap();

        // Kept as the stored float16; non-finite samples become NaN.
        let mut v = ChannelValues::new(20, false, false, 3);
        v.push(sample(0x3C00)); // 1.0
        v.push(sample(0x7C00)); // +inf
        v.push_default();
        v.non_finite_to_nan();
        match &v {
            ChannelValues::Float16(vals) => {
                assert_eq!(vals[0].to_bits(), 0x3C00);
                assert!(vals[1].is_nan());
                assert_eq!(vals[2].to_bits(), 0);
            }
            _ => panic!("expected Float16"),
        }

        // A sample of another variant is converted, not reinterpreted. The
        // parser never does this to a Float16 vector; `push` is public.
        let mut v = ChannelValues::new(20, false, false, 5);
        v.push(SampleValue::Int32(3));
        v.push(SampleValue::Float32(-2.5));
        v.push(SampleValue::Float32(1.0 + 2f32.powi(-11))); // halfway: ties to even
        v.push(SampleValue::Float32(1.0 + 2f32.powi(-11) + 2f32.powi(-22))); // just above
        v.push(SampleValue::Int32(70_000)); // past the float16 range
        match &v {
            ChannelValues::Float16(vals) => {
                assert_eq!(vals[0].to_f32(), 3.0);
                assert_eq!(vals[1].to_f32(), -2.5);
                assert_eq!(vals[2].to_bits(), 0x3C00);
                assert_eq!(vals[3].to_bits(), 0x3C01);
                assert_eq!(vals[4], half::f16::INFINITY);
            }
            _ => panic!("expected Float16"),
        }

        // Volts: the float16 millivolts are widened, then divided in float32.
        let mut v = ChannelValues::new(20, true, false, 1);
        v.push(sample(0x7180)); // 11264 mV
        v.apply_mv_to_v();
        match &v {
            ChannelValues::Float32(vals) => assert_eq!(vals[0], 11264.0f32 / 1000.0),
            _ => panic!("expected Float32"),
        }
    }

    #[test]
    fn test_channel_values_push_and_mv_to_v() {
        let mut v = ChannelValues::Float64(Vec::new());
        v.push(crate::decoders::SampleValue::Int32(12500));
        v.apply_mv_to_v();
        match v {
            ChannelValues::Float64(vals) => assert!((vals[0] - 12.5).abs() < 0.001),
            _ => panic!("wrong variant"),
        }
    }

    // ── ProcessedLap integration ───────────────────────────────────────

    #[test]
    fn test_get_processed_laps_from_parse_result() {
        let chs_bytes = make_chs_bytes(0, "RPM", "Engine RPM", 0, 4, 15, 0);
        let chs_frame = make_header_frame("CHS", 0, &chs_bytes);
        let lap_payload = make_lap_payload(0, 1, 60000, 60000);
        let lap_frame = make_header_frame("LAP", 0, &lap_payload);
        let s_msg = make_s_message(1000, 0, &5000i32.to_le_bytes());
        let stream = build_xrk_stream(&[chs_frame, lap_frame], &[s_msg]);
        let result = parse_xrk(&stream, None).unwrap();
        let laps = get_processed_laps(&result).unwrap();
        assert_eq!(laps.len(), 1);
        assert_eq!(laps[0].num, 0);
    }

    // ── time_offset computation ────────────────────────────────────────

    #[test]
    fn test_time_offset_from_data_messages() {
        let chs_bytes = make_chs_bytes(0, "RPM", "Engine RPM", 0, 4, 15, 0);
        let chs_frame = make_header_frame("CHS", 0, &chs_bytes);
        let s1 = make_s_message(5000, 0, &100i32.to_le_bytes());
        let s2 = make_s_message(10000, 0, &200i32.to_le_bytes());
        let stream = build_xrk_stream(&[chs_frame], &[s1, s2]);
        let result = parse_xrk(&stream, None).unwrap();
        // time_offset should be 5000 (minimum timecode)
        assert_eq!(result.time_offset, 5000);
        // channel timecodes should be relative: [0, 5000]
        let ch = &result.channel_data[&0];
        assert_eq!(ch.timecodes[0], 0);
        assert_eq!(ch.timecodes[1], 5000);
    }

    // ── Progress callback ──────────────────────────────────────────────

    #[test]
    fn test_parse_xrk_with_progress_callback() {
        use std::sync::atomic::{AtomicUsize, Ordering};
        let count = AtomicUsize::new(0);
        let cb = |_current: usize, _total: usize| {
            count.fetch_add(1, Ordering::Relaxed);
        };
        let chs_bytes = make_chs_bytes(0, "RPM", "Engine RPM", 0, 4, 15, 0);
        let chs_frame = make_header_frame("CHS", 0, &chs_bytes);
        let stream = build_xrk_stream(&[chs_frame], &[]);
        let _ = parse_xrk(&stream, Some(&cb));
        // A stream far below DEFAULT_PROGRESS_INTERVAL never reaches a callback.
        assert_eq!(count.load(Ordering::Relaxed), 0);
    }

    #[test]
    fn test_progress_callback_fires_at_the_requested_interval() {
        use std::sync::Mutex;
        // 200 sequential LAP frames of 40 bytes each: an 8000-byte stream made
        // only of header messages, which is where the interval is checked.
        let frames: Vec<Vec<u8>> = (1..=200u16)
            .map(|n| make_header_frame("LAP", 0, &make_lap_payload(0, n, 1000, 1000 * n as u32)))
            .collect();
        let stream = build_xrk_stream(&frames, &[]);
        assert!(stream.len() > MIN_PROGRESS_INTERVAL);

        let calls = Mutex::new(Vec::new());
        let cb = |current: usize, total: usize| calls.lock().unwrap().push((current, total));
        parse_xrk_with_interval(&stream, Some(&cb), MIN_PROGRESS_INTERVAL).unwrap();

        let calls = calls.into_inner().unwrap();
        assert!(
            !calls.is_empty(),
            "no progress callback on a {}-byte stream",
            stream.len()
        );
        assert!(
            calls.windows(2).all(|w| w[0].0 < w[1].0),
            "positions must increase"
        );
        assert!(calls
            .iter()
            .all(|&(cur, tot)| cur <= tot && tot == stream.len()));

        // Below the floor the interval is clamped, so asking for 1 byte gives
        // the same schedule as asking for the floor.
        let clamped = Mutex::new(Vec::new());
        let cb2 = |current: usize, total: usize| clamped.lock().unwrap().push((current, total));
        parse_xrk_with_interval(&stream, Some(&cb2), 1).unwrap();
        assert_eq!(clamped.into_inner().unwrap(), calls);
    }

    // ── Header message parsing ─────────────────────────────────────────

    #[test]
    fn gps_inputs_keep_duplicate_logger_words_in_source_order() {
        let a = [0u8; 56];
        let mut b = a;
        b[4] = 40;
        let frames = [
            make_header_frame("GPS", 1, &a),
            make_header_frame("GPS1", 1, &b),
        ];
        assert_eq!(
            parse_xrk(&frames.concat(), None).unwrap().gps_data,
            [a, b].concat()
        );
    }

    #[test]
    fn test_header_message_stored() {
        let lap_payload = make_lap_payload(0, 1, 60000, 60000);
        let lap_frame = make_header_frame("LAP", 0, &lap_payload);
        let result = parse_xrk(&lap_frame, None).unwrap();
        let lap_token = tokens::lap();
        assert!(result.header_messages.contains_key(&lap_token));
        assert_eq!(result.header_messages[&lap_token].len(), 1);
    }

    // ── M-message mms=0 warning (G) ───────────────────────────────────

    #[test]
    fn test_m_message_mms_zero_rejected() {
        // sample_period_us=0 → mms=0 → M messages should be skipped
        let chs_bytes = make_chs_bytes(0, "TPS", "Throttle", 1, 2, 1, 0);
        let chs_frame = make_header_frame("CHS", 0, &chs_bytes);
        let mut samples = Vec::new();
        samples.extend_from_slice(&100u16.to_le_bytes());
        let m_msg = make_m_message(1000, 0, 1, &samples);
        let stream = build_xrk_stream(&[chs_frame], &[m_msg]);
        let result = parse_xrk(&stream, None).unwrap();
        // M-message should be skipped since mms=0
        assert!(!result.channel_data.contains_key(&0));
    }

    // ── Decoder types ──────────────────────────────────────────────────

    #[test]
    fn test_parse_xrk_uint8_decoder() {
        // decoder_type=13 → u8, byte_size=1
        let chs_bytes = make_chs_bytes(0, "GEAR", "Gear", 13, 1, 31, 0);
        let chs_frame = make_header_frame("CHS", 0, &chs_bytes);
        let s_msg = make_s_message(1000, 0, &[3]);
        let stream = build_xrk_stream(&[chs_frame], &[s_msg]);
        let result = parse_xrk(&stream, None).unwrap();
        let ch = &result.channel_data[&0];
        match &ch.values {
            ChannelValues::UInt8(v) => assert_eq!(v[0], 3),
            _ => panic!("expected UInt8"),
        }
    }

    #[test]
    fn test_parse_xrk_int16_decoder() {
        // decoder_type=4 → i16, byte_size=2
        let chs_bytes = make_chs_bytes(0, "STEER", "Steering", 4, 2, 4, 0);
        let chs_frame = make_header_frame("CHS", 0, &chs_bytes);
        let sample = (-300i16).to_le_bytes();
        let s_msg = make_s_message(1000, 0, &sample);
        let stream = build_xrk_stream(&[chs_frame], &[s_msg]);
        let result = parse_xrk(&stream, None).unwrap();
        let ch = &result.channel_data[&0];
        match &ch.values {
            ChannelValues::Int16(v) => assert_eq!(v[0], -300),
            _ => panic!("expected Int16"),
        }
    }

    // ── V2/V3 (c) channel_field resolution (issue #195) ───────────────

    /// CHS of an expansion-device channel with 2-byte samples: hardware_id 1,
    /// the given hardware_ref and source_channel_id.
    fn make_expansion_chs(
        index: u16,
        name: &str,
        decoder_type: u8,
        period_us: u32,
        hardware_ref: u32,
        source_channel_id: u16,
    ) -> Vec<u8> {
        make_expansion_chs_sized(
            index,
            name,
            decoder_type,
            2,
            period_us,
            hardware_ref,
            source_channel_id,
        )
    }

    fn make_expansion_chs_sized(
        index: u16,
        name: &str,
        decoder_type: u8,
        data_size: u8,
        period_us: u32,
        hardware_ref: u32,
        source_channel_id: u16,
    ) -> Vec<u8> {
        let mut data = make_chs_bytes(index, "Exp", name, decoder_type, data_size, 0, period_us);
        data[4..6].copy_from_slice(&1u16.to_le_bytes()); // hardware_id
        data[6..8].copy_from_slice(&source_channel_id.to_le_bytes());
        data[8..12].copy_from_slice(&hardware_ref.to_le_bytes());
        data[16] = 1; // source_type: internal
        make_header_frame("CHS", 1, &data)
    }

    fn f16_bytes(values: &[f32]) -> Vec<u8> {
        values
            .iter()
            .flat_map(|&v| half::f16::from_f32(v).to_le_bytes())
            .collect()
    }

    fn make_v2(channel_field: u16, timecode: i32, v0: f32, v1: f32) -> Vec<u8> {
        make_c_message_raw(0, channel_field, 0x84, 8, timecode, &f16_bytes(&[v0, v1]))
    }

    fn make_v3(channel_field: u16, v: f32) -> Vec<u8> {
        let mut msg = vec![b'(', b'c', 1];
        msg.extend_from_slice(&channel_field.to_le_bytes());
        msg.extend_from_slice(&[0x84, 2]);
        msg.extend_from_slice(&f16_bytes(&[v]));
        msg.push(b')');
        msg
    }

    /// (logger timecode, value) pairs of a float16 channel.
    fn f16_samples(result: &ParseResult, index: u16) -> Vec<(i64, f32)> {
        let ch = &result.channel_data[&index];
        let ChannelValues::Float16(values) = &ch.values else {
            panic!("channel {index}: expected Float16");
        };
        ch.timecodes
            .iter()
            .zip(values)
            .map(|(&t, v)| (t + result.time_offset, v.to_f32()))
            .collect()
    }

    /// The clock channel and its (S sample at 500 ms, the earliest timecode.
    fn clock() -> (Vec<u8>, Vec<u8>) {
        let chs = make_header_frame(
            "CHS",
            1,
            &make_chs_bytes(0, "Clk", "Clock", 1, 2, 0, 10_000),
        );
        (chs, make_s_message(500, 0, &1u16.to_le_bytes()))
    }

    #[test]
    fn test_v2v3_field_resolves_to_encoded_index_not_source_id_order() {
        // Source IDs run against CHS order on both devices (as LateralAcc 21
        // and InlineAcc 20 on the issue68 logger); each field still lands on
        // the CHS index it encodes, (field & 0x0FFF) >> 3.
        let (clock_chs, clock_sample) = clock();
        let headers = [
            clock_chs,
            make_expansion_chs(2, "Pot A", 20, 2000, 7, 31),
            make_expansion_chs(3, "Pot B", 20, 2000, 7, 30),
            make_expansion_chs(5, "Lateral", 20, 10_000, 9, 21),
            make_expansion_chs(6, "Inline", 20, 10_000, 9, 20),
            make_expansion_chs(7, "Vertical", 20, 10_000, 9, 22),
        ];
        let msgs = [
            clock_sample,
            make_v2(0x1010, 1000, 10.0, 11.0),
            make_v2(0x1018, 1000, 20.0, 21.0),
            make_v2(0x102C, 1000, 0.25, 0.5),
            make_v3(0x1014, 12.0),
            make_v2(0x1014, 1006, 13.0, 14.0),
            make_v2(0x101C, 1006, 22.0, 23.0),
            make_v2(0x102C, 1010, 0.75, 1.0),
            make_v2(0x1034, 1020, -2.0, -3.0),
            make_v2(0x103C, 1030, -1.0, -1.25),
        ];
        let result = parse_xrk(&build_xrk_stream(&headers, &msgs), None).unwrap();
        assert_eq!(result.time_offset, 500);
        // Times and values are AiM's DLL's on this stream (both builds,
        // issue #196): Pot A's base V2 completes with its V3; Pot B's +4 V2
        // is dropped (a V2 is pending) but completes the base V2's group.
        assert_eq!(
            f16_samples(&result, 2),
            [
                (1000, 11.0),
                (1002, 12.0),
                (1004, 10.0),
                (1006, 14.0),
                (1008, 13.0)
            ]
        );
        assert_eq!(f16_samples(&result, 3), [(1000, 21.0), (1002, 20.0)]);
        assert_eq!(
            f16_samples(&result, 5),
            [(1000, 0.5), (1010, 0.25), (1020, 0.75)]
        );
        assert_eq!(f16_samples(&result, 6), [(1020, -3.0), (1030, -2.0)]);
        assert_eq!(f16_samples(&result, 7), [(1030, -1.25), (1040, -1.0)]);
    }

    #[test]
    fn test_v2v3_field_without_chs_is_dropped_without_shifting() {
        // 0x1010/0x1014 encode index 2 and 0x1034 index 6, which have no
        // CHS. Their samples are dropped and every other field keeps its own
        // channel. 0x1044 encodes 8, an int16 channel, read as int16.
        let (clock_chs, clock_sample) = clock();
        let headers = [
            clock_chs,
            make_expansion_chs(3, "Pot B", 20, 2000, 7, 30),
            make_expansion_chs(5, "Lateral", 20, 10_000, 9, 21),
            make_expansion_chs(7, "Vertical", 20, 10_000, 9, 22),
            make_expansion_chs(8, "Counter", 4, 10_000, 9, 23),
        ];
        let msgs = [
            clock_sample,
            make_v2(0x1010, 1000, 90.0, 91.0),
            make_v2(0x1018, 1000, 20.0, 21.0),
            make_v2(0x102C, 1000, 0.25, 0.5),
            make_v3(0x1014, 92.0),
            make_v2(0x1014, 1006, 93.0, 94.0),
            make_v2(0x101C, 1006, 22.0, 23.0),
            make_v2(0x102C, 1010, 0.75, 1.0),
            make_v2(0x1034, 1020, -2.0, -3.0),
            make_v2(0x103C, 1030, -1.0, -1.25),
            make_v2(0x1044, 1040, 7.0, 8.0),
        ];
        let result = parse_xrk(&build_xrk_stream(&headers, &msgs), None).unwrap();
        assert_eq!(result.time_offset, 500);
        // AiM's DLL's times and values on this stream (both builds).
        assert_eq!(f16_samples(&result, 3), [(1000, 21.0), (1002, 20.0)]);
        assert_eq!(
            f16_samples(&result, 5),
            [(1000, 0.5), (1010, 0.25), (1020, 0.75)]
        );
        assert_eq!(f16_samples(&result, 7), [(1030, -1.25), (1040, -1.0)]);
        // float16 7.0 and 8.0 read as int16.
        assert!(matches!(
            result.channel_data[&8].values,
            ChannelValues::Int16(_)
        ));
        assert_eq!(timed_values(&result, 8), [(1040, 18432.0), (1050, 18176.0)]);
    }

    fn make_v2_raw(channel_field: u16, timecode: i32, payload: [u8; 4]) -> Vec<u8> {
        make_c_message_raw(0, channel_field, 0x84, 8, timecode, &payload)
    }

    fn make_v3_raw(channel_field: u16, payload: [u8; 2]) -> Vec<u8> {
        let mut msg = vec![b'(', b'c', 1];
        msg.extend_from_slice(&channel_field.to_le_bytes());
        msg.extend_from_slice(&[0x84, 2]);
        msg.extend_from_slice(&payload);
        msg.push(b')');
        msg
    }

    /// (logger timecode, value as f64) pairs of a channel of any value type.
    fn timed_values(result: &ParseResult, index: u16) -> Vec<(i64, f64)> {
        let ch = &result.channel_data[&index];
        let values: Vec<f64> = match &ch.values {
            ChannelValues::UInt8(v) => v.iter().map(|&x| x as f64).collect(),
            ChannelValues::UInt16(v) => v.iter().map(|&x| x as f64).collect(),
            ChannelValues::Int16(v) => v.iter().map(|&x| x as f64).collect(),
            ChannelValues::Int32(v) => v.iter().map(|&x| x as f64).collect(),
            ChannelValues::UInt32(v) => v.iter().map(|&x| x as f64).collect(),
            ChannelValues::Float16(v) => v.iter().map(|x| x.to_f64()).collect(),
            ChannelValues::Float32(v) => v.iter().map(|&x| x as f64).collect(),
            ChannelValues::Float64(v) => v.clone(),
        };
        ch.timecodes
            .iter()
            .map(|&t| t + result.time_offset)
            .zip(values)
            .collect()
    }

    #[test]
    fn test_v2v3_payload_is_split_by_the_channel_sample_size() {
        // A group (a V2's 4 bytes, then a pending V3's 2) holds count / z
        // samples of the channel's own size z, s1 .. s(k-1), s0 in time
        // order, the channel's period apart from the V2 timecode; none when
        // count is not a multiple of z. Every time and value below is AiM's
        // DLL's on this stream (both builds, issues #195 and #196); the DLL
        // rounds int32 values to float32, libxrk keeps them exact.
        let (clock_chs, clock_sample) = clock();
        let headers = [
            clock_chs,
            make_expansion_chs_sized(2, "O8", 13, 1, 10_000, 9, 2),
            make_expansion_chs_sized(3, "O16", 4, 2, 10_000, 9, 3),
            make_expansion_chs_sized(4, "OU16", 1, 2, 10_000, 9, 4),
            make_expansion_chs_sized(5, "O32", 0, 4, 10_000, 9, 5),
            make_expansion_chs_sized(6, "OF32", 6, 4, 10_000, 9, 6),
            make_expansion_chs_sized(7, "OF16", 20, 2, 10_000, 9, 7),
            make_expansion_chs_sized(8, "P8", 13, 1, 2000, 7, 8),
            make_expansion_chs_sized(9, "P16", 4, 2, 2000, 7, 9),
            make_expansion_chs_sized(10, "P32", 0, 4, 2000, 7, 10),
        ];
        let mut msgs = vec![clock_sample];
        for (base, t) in [(0x1040u16, 1000), (0x1048, 1100), (0x1050, 1200)] {
            msgs.extend([
                make_v2_raw(base, t, [1, 2, 3, 4]),
                make_v3_raw(base | 4, [5, 6]),
                make_v2_raw(base | 4, t + 6, [7, 8, 9, 10]),
                make_v3_raw(base | 4, [11, 12]),
                make_v2_raw(base, t + 10, [13, 14, 15, 16]),
            ]);
        }
        for (field, t) in [
            (0x1014u16, 1500),
            (0x101C, 1600),
            (0x1024, 1700),
            (0x102C, 1800),
            (0x1034, 1900),
            (0x103C, 2000),
        ] {
            msgs.push(make_v2_raw(field, t, [0x11, 0x12, 0x13, 0x14]));
            msgs.push(make_v2_raw(field, t + 40, [0x21, 0x22, 0x23, 0x24]));
        }
        let result = parse_xrk(&build_xrk_stream(&headers, &msgs), None).unwrap();
        assert_eq!(result.time_offset, 500);
        assert!(matches!(
            result.channel_data[&2].values,
            ChannelValues::UInt8(_)
        ));
        assert_eq!(
            timed_values(&result, 2),
            [
                (1500, 18.0),
                (1510, 19.0),
                (1520, 20.0),
                (1530, 17.0),
                (1540, 34.0),
                (1550, 35.0),
                (1560, 36.0),
                (1570, 33.0)
            ]
        );
        let o16 = [
            (1600, 5139.0),
            (1610, 4625.0),
            (1640, 9251.0),
            (1650, 8737.0),
        ];
        assert!(matches!(
            result.channel_data[&3].values,
            ChannelValues::Int16(_)
        ));
        assert_eq!(timed_values(&result, 3), o16);
        assert!(matches!(
            result.channel_data[&4].values,
            ChannelValues::UInt16(_)
        ));
        let ou16: Vec<(i64, f64)> = o16.iter().map(|&(t, v)| (t + 100, v)).collect();
        assert_eq!(timed_values(&result, 4), ou16);
        assert!(matches!(
            result.channel_data[&5].values,
            ChannelValues::Int32(_)
        ));
        assert_eq!(
            timed_values(&result, 5),
            [(1800, 336794129.0), (1840, 606282273.0)]
        );
        let f32_of = |b: [u8; 4]| f32::from_le_bytes(b) as f64;
        assert_eq!(
            timed_values(&result, 6),
            [
                (1900, f32_of([0x11, 0x12, 0x13, 0x14])),
                (1940, f32_of([0x21, 0x22, 0x23, 0x24]))
            ]
        );
        let f16_of = |bits: u16| half::f16::from_bits(bits).to_f64();
        assert_eq!(
            timed_values(&result, 7),
            [
                (2000, f16_of(0x1413)),
                (2010, f16_of(0x1211)),
                (2040, f16_of(0x2423)),
                (2050, f16_of(0x2221))
            ]
        );
        // uint8 pair: base V2 + V3 (6 samples), then the +4 V2's group,
        // whose first three samples are not later than the last kept one.
        assert_eq!(
            timed_values(&result, 8),
            [
                (1000, 2.0),
                (1002, 3.0),
                (1004, 4.0),
                (1006, 5.0),
                (1008, 6.0),
                (1010, 1.0),
                (1012, 7.0)
            ]
        );
        // int16 pair: V2 word 1, V3, V2 word 0, then the +4 V2's group.
        assert_eq!(
            timed_values(&result, 9),
            [
                (1100, 1027.0),
                (1102, 1541.0),
                (1104, 513.0),
                (1106, 2569.0),
                (1108, 2055.0)
            ]
        );
        // int32 pair: a group with a V3 is 6 bytes, no whole int32 sample;
        // the +4 V2's own group is one sample.
        assert_eq!(timed_values(&result, 10), [(1206, 168364039.0)]);
    }

    #[test]
    fn test_v1_and_v2_share_one_accumulator_in_file_order() {
        // A V1 and V2 messages on one channel (10 ms) go through one
        // strictly-increasing filter in file order. AiM's DLL returns
        // exactly these (time, value) pairs on this stream (both builds).
        let (clock_chs, clock_sample) = clock();
        let headers = [
            clock_chs,
            make_expansion_chs_sized(2, "Mixed", 4, 2, 10_000, 7, 2),
        ];
        let v1 = |t: i32, v: i16| make_c_message_raw(0, (2 << 3) | 4, 0x84, 6, t, &v.to_le_bytes());
        let v2 = |t: i32, w0: i16, w1: i16| {
            let mut payload = [0u8; 4];
            payload[..2].copy_from_slice(&w0.to_le_bytes());
            payload[2..].copy_from_slice(&w1.to_le_bytes());
            make_v2_raw(0x1014, t, payload)
        };
        let msgs = [
            clock_sample,
            v1(1000, 1),
            v2(1000, 10, 11),
            v2(1020, 20, 21),
            v1(1025, 2),
            v1(1060, 3),
            v2(1050, 30, 31),
            v2(1070, 40, 41),
        ];
        let result = parse_xrk(&build_xrk_stream(&headers, &msgs), None).unwrap();
        assert_eq!(
            timed_values(&result, 2),
            [
                (1000, 1.0),
                (1010, 10.0),
                (1020, 21.0),
                (1030, 20.0),
                (1060, 3.0),
                (1070, 41.0),
                (1080, 40.0)
            ]
        );
    }
}
