//! GPS processing for 56-byte NAV-SOL and partial NAV-PVT records.
//! See GPSPayload and MixedGPSPayload in `spec/xrk_format.py` and
//! `spec/docs/companion.md` section 5 for the 14 derived channels.

use std::f64::consts::PI;

use crate::utils as gps_utils;

/// Result of GPS decoding: 14 GPS channels with shared timecodes.
#[derive(Debug)]
pub struct GpsDecodeResult {
    pub timecodes: Vec<i64>,
    // Float64 channels (position/speed)
    pub speed: Vec<f64>,
    pub latitude: Vec<f64>,
    pub longitude: Vec<f64>,
    pub altitude: Vec<f64>,
    /// GPS time of week [ms], raw from the receiver (uint32, wraps weekly).
    pub itow: Vec<f64>,
    // Float32 channels (NAV-SOL raw fields + derived)
    pub satellites: Vec<f32>,
    pub fix: Vec<f32>,
    pub pdop: Vec<f32>,
    pub position_accuracy: Vec<f32>,
    pub velocity_accuracy: Vec<f32>,
    pub inline_acc: Vec<f32>,
    pub lateral_acc: Vec<f32>,
    pub yaw_rate: Vec<f32>,
    /// GPS week number, raw from the receiver.
    pub week: Vec<f32>,
}

/// GPS channel definition for Arrow table metadata.
pub struct GpsChannelDef {
    pub name: &'static str,
    pub units: &'static str,
    pub dec_pts: u32,
    pub interpolate: bool,
    pub is_f64: bool,
}

/// All 14 GPS channel definitions in order.
pub const GPS_CHANNEL_DEFS: &[GpsChannelDef] = &[
    GpsChannelDef {
        name: "GPS Speed",
        units: "m/s",
        dec_pts: 1,
        interpolate: true,
        is_f64: true,
    },
    GpsChannelDef {
        name: "GPS Latitude",
        units: "deg",
        dec_pts: 4,
        interpolate: true,
        is_f64: true,
    },
    GpsChannelDef {
        name: "GPS Longitude",
        units: "deg",
        dec_pts: 4,
        interpolate: true,
        is_f64: true,
    },
    GpsChannelDef {
        name: "GPS Altitude",
        units: "m",
        dec_pts: 1,
        interpolate: true,
        is_f64: true,
    },
    GpsChannelDef {
        name: "GPS_Satellites",
        units: "",
        dec_pts: 0,
        interpolate: false,
        is_f64: false,
    },
    GpsChannelDef {
        name: "GPS_Fix",
        units: "",
        dec_pts: 0,
        interpolate: false,
        is_f64: false,
    },
    GpsChannelDef {
        name: "GPS_pDOP",
        units: "",
        dec_pts: 2,
        interpolate: false,
        is_f64: false,
    },
    GpsChannelDef {
        name: "GPS_Position_Accuracy",
        units: "m",
        dec_pts: 2,
        interpolate: true,
        is_f64: false,
    },
    GpsChannelDef {
        name: "GPS_Velocity_Accuracy",
        units: "m/s",
        dec_pts: 2,
        interpolate: true,
        is_f64: false,
    },
    GpsChannelDef {
        name: "GPS_InlineAcc",
        units: "g",
        dec_pts: 2,
        interpolate: true,
        is_f64: false,
    },
    GpsChannelDef {
        name: "GPS_LateralAcc",
        units: "g",
        dec_pts: 2,
        interpolate: true,
        is_f64: false,
    },
    GpsChannelDef {
        name: "GPS_Yaw_Rate",
        units: "deg/s",
        dec_pts: 1,
        interpolate: true,
        is_f64: false,
    },
    GpsChannelDef {
        name: "GPS_ITOW",
        units: "ms",
        dec_pts: 0,
        interpolate: false,
        is_f64: true,
    },
    GpsChannelDef {
        name: "GPS_Week",
        units: "",
        dec_pts: 0,
        interpolate: false,
        is_f64: false,
    },
];

/// Decode 56-byte GPS records (NAV-SOL or a partial NAV-PVT) into 14 channels.
pub fn decode_gps(
    gps_data: &[u8],
    time_offset: i64,
) -> Result<Option<GpsDecodeResult>, crate::Error> {
    decode_with_clock(gps_data, time_offset, &[])
}

pub(crate) fn decode_with_clock(
    gps_data: &[u8],
    time_offset: i64,
    gnfi: &[i64],
) -> Result<Option<GpsDecodeResult>, crate::Error> {
    if gps_data.is_empty() {
        return Ok(None);
    }
    let (rows, tail) = gps_data.as_chunks::<56>();
    if !tail.is_empty() {
        return Err(crate::Error::InvalidData(format!(
            "GPS data length {} is not a multiple of 56",
            gps_data.len()
        )));
    }

    let n = rows.len();
    let mut raw_timecodes: Vec<i32> = rows.iter().map(|row| word(row, 0)).collect();
    // Fix timecodes for old MXP firmware (upper 16-bit corruption)
    fix_timecodes(&mut raw_timecodes);

    // Apply time offset
    let mut timecodes: Vec<i64> = raw_timecodes
        .iter()
        .map(|&tc| tc as i64 - time_offset)
        .collect();

    let mut latitude = vec![f64::NAN; n];
    let mut longitude = vec![f64::NAN; n];
    let mut altitude = vec![f64::NAN; n];
    let mut speed = vec![f64::NAN; n];
    let mut heading_deg = vec![f64::NAN; n];
    let mut itow = vec![f64::NAN; n];
    let mut satellites = vec![f32::NAN; n];
    let mut fix = vec![f32::NAN; n];
    let mut pdop = vec![f32::NAN; n];
    let mut position_accuracy = vec![f32::NAN; n];
    let mut velocity_accuracy = vec![f32::NAN; n];
    let mut week = vec![f32::NAN; n];

    for (i, row) in rows.iter().enumerate() {
        // #125: repeated logger word, second timecode and 48 bytes of NAV-PVT.
        // Only reinterpret a duplicate if iTOW cannot be NAV-SOL fTOW (±500000 ns).
        let week_or_year = u16::from_le_bytes([row[12], row[13]]);
        if i > 0
            && i + 1 < n
            && raw_timecodes[i - 1] == raw_timecodes[i]
            && raw_timecodes[i + 1].checked_sub(raw_timecodes[i]) == Some(80)
            && word(row, 0).checked_add(40) == Some(word(row, 4))
            && (2000..=2099).contains(&week_or_year)
            && word(row, 8).unsigned_abs() > 500_000
        {
            let t = timecodes[i] + 40;
            if let Some((lat, lon, alt, tow)) =
                check_mixed(&rows[i - 1..=i + 1], week_or_year, t, gnfi)
            {
                timecodes[i] = t;
                (latitude[i], longitude[i], altitude[i], itow[i]) = (lat, lon, alt, tow);
                fix[i] = row[28] as f32;
                satellites[i] = row[31] as f32;
            }
            // Missing speed and heading propagate through this and the next difference.
            continue;
        }

        // NAV-SOL
        itow[i] = word(row, 4) as u32 as f64;
        week[i] = week_or_year as f32;
        fix[i] = row[14] as f32;
        satellites[i] = row[51] as f32;
        pdop[i] = u16::from_le_bytes([row[48], row[49]]) as f32 / 100.0;
        position_accuracy[i] = word(row, 28) as u32 as f32 / 100.0;
        velocity_accuracy[i] = word(row, 44) as u32 as f32 / 100.0;

        let (lat, lon, alt) = nav_sol_position(row);
        (latitude[i], longitude[i], altitude[i]) = (lat, lon, alt);

        let vx = word(row, 32) as f64;
        let vy = word(row, 36) as f64;
        let vz = word(row, 40) as f64;
        speed[i] = (vx * vx + vy * vy + vz * vz).sqrt() / 100.0;
        let (v_east, v_north) =
            gps_utils::ecef_velocity_to_enu(vx, vy, vz, lat * (PI / 180.0), lon * (PI / 180.0));
        heading_deg[i] = v_east.atan2(v_north) * (180.0 / PI);
    }

    // Time deltas (seconds), with zero-protection
    // dt_sec = diff(timecodes_raw) / 1000.0; where dt <= 0 → inf
    let dt_sec: Vec<f64> = (1..n)
        .map(|i| {
            let dt = (raw_timecodes[i] - raw_timecodes[i - 1]) as f64 / 1000.0;
            if dt > 0.0 {
                dt
            } else {
                f64::INFINITY
            }
        })
        .collect();

    // GPS_InlineAcc = d(speed)/dt / 9.81 (g)
    let mut inline_acc = Vec::with_capacity(n);
    inline_acc.push(0.0f32);
    for i in 0..dt_sec.len() {
        let dv = speed[i + 1] - speed[i];
        inline_acc.push((dv / dt_sec[i] / 9.81) as f32);
    }

    // GPS_Yaw_Rate = d(heading)/dt (deg/s) with ±180° wrap handling.
    // Kept in float64 for the lateral-acceleration product (matching
    // Cython, which uses the intermediate float64 yaw rate there); the
    // yaw-rate channel itself is float32.
    let mut yaw_rate_f64 = Vec::with_capacity(n);
    yaw_rate_f64.push(0.0f64);
    for i in 0..dt_sec.len() {
        let mut dh = heading_deg[i + 1] - heading_deg[i];
        if dh > 180.0 {
            dh -= 360.0;
        }
        if dh < -180.0 {
            dh += 360.0;
        }
        yaw_rate_f64.push(dh / dt_sec[i]);
    }
    let yaw_rate: Vec<f32> = yaw_rate_f64.iter().map(|&v| v as f32).collect();

    // GPS_LateralAcc = speed × yaw_rate × π/180 / 9.81 (g)
    let lateral_acc: Vec<f32> = (0..n)
        .map(|i| (((speed[i] * yaw_rate_f64[i]) * (PI / 180.0)) / 9.81) as f32)
        .collect();

    Ok(Some(GpsDecodeResult {
        timecodes,
        speed,
        latitude,
        longitude,
        altitude,
        itow,
        satellites,
        fix,
        pdop,
        position_accuracy,
        velocity_accuracy,
        inline_acc,
        lateral_acc,
        yaw_rate,
        week,
    }))
}

/// Fix timecodes for old MXP firmware that butchers the upper 16 bits.
///
/// If any timecode goes backwards, reconstruct using only the bottom 16 bits
/// with wrap-around detection.
pub fn fix_timecodes(timecodes: &mut [i32]) {
    if timecodes.len() < 2 {
        return;
    }

    // Check if any timecode goes backwards
    let has_backwards = timecodes.windows(2).any(|w| w[1] < w[0]);
    if !has_backwards {
        return;
    }

    // Phase unwrap: place each sample at the multiple of 65536 CLOSEST to its
    // predecessor, i.e. fold the low-16 delta into [-32768, +32767]. A
    // backwards step therefore only reads as a rollover when it is near 65536;
    // smaller ones (out-of-order records, a replayed block, an all-zero dropout
    // record) keep their true time instead of inflating every later sample by
    // 65536ms. See spec/xrk_format.py reconstruct_gps_timecodes().
    //
    // timecodes[i - 1] is already reconstructed here, but stays congruent to
    // the raw value mod 65536, so the low-16 delta is unaffected.
    #[allow(clippy::needless_range_loop)]
    for i in 1..timecodes.len() {
        let delta = (((timecodes[i].wrapping_sub(timecodes[i - 1])) & 0xFFFF) ^ 0x8000) - 0x8000;
        timecodes[i] = timecodes[i - 1].wrapping_add(delta);
    }
}

fn word(row: &[u8; 56], offset: usize) -> i32 {
    i32::from_le_bytes(row[offset..offset + 4].try_into().unwrap())
}

fn nav_sol_position(row: &[u8; 56]) -> (f64, f64, f64) {
    let x = word(row, 16);
    let y = word(row, 20);
    let z = word(row, 24);
    // Before a fix, all-zero ECEF means unknown position (companion.md section 5).
    if (x, y, z) == (0, 0, 0) {
        return (f64::NAN, f64::NAN, f64::NAN);
    }
    gps_utils::ecef2lla_vermeille2003(x as f64 / 100.0, y as f64 / 100.0, z as f64 / 100.0)
}

fn check_mixed(rows: &[[u8; 56]], year: u16, t: i64, gnfi: &[i64]) -> Option<(f64, f64, f64, f64)> {
    let row = &rows[1];
    let tow = word(row, 8) as f64;
    let lat = word(row, 36) as f64 / 1e7;
    let lon = word(row, 32) as f64 / 1e7;
    let alt = word(row, 40) as f64 / 1000.0;
    let days = match row[14] {
        2 => 28 + u8::from(year.is_multiple_of(4)),
        4 | 6 | 9 | 11 => 30,
        1..=12 => 31,
        _ => 0,
    };
    let valid_date = (1..=days).contains(&row[15])
        && matches!(row[16..19], [0..=23, 0..=59, 0..=59])
        && row[19] & 7 == 7;
    let valid_fix = matches!(row[28..32], [3, flags, _, 1..=64] if flags & 1 == 1)
        && lat.abs() <= 90.0
        && lon.abs() <= 180.0
        && (1..=100_000).contains(&word(row, 48))
        && (1..=100_000).contains(&word(row, 52));
    let clocks_match = (gnfi.is_empty() || gnfi.iter().any(|g| g.abs_diff(t) <= 2))
        && word(&rows[0], 4) as u32 as f64 + 40.0 == tow
        && word(&rows[2], 4) as u32 as f64 - 40.0 == tow
        && rows[0][12..14] == rows[2][12..14];
    let nearby = |neighbor: &[u8; 56]| {
        let (nlat, nlon, nalt) = nav_sol_position(neighbor);
        neighbor[14] == 3
            && (nlat - lat).abs() < 0.0001
            && (nlon - lon).abs() < 0.0001
            && (nalt - alt).abs() < 10.0
    };
    (valid_date && valid_fix && clocks_match && nearby(&rows[0]) && nearby(&rows[2]))
        .then_some((lat, lon, alt, tow))
}

impl GpsDecodeResult {
    /// Get ECEF positions in meters for lap detection (XYZ array).
    pub fn ecef_positions(&self, gps_data: &[u8]) -> Vec<[f64; 3]> {
        let n = gps_data.len() / 56;
        (0..n)
            .map(|i| {
                let off = i * 56;
                let x = i32::from_le_bytes([
                    gps_data[off + 16],
                    gps_data[off + 17],
                    gps_data[off + 18],
                    gps_data[off + 19],
                ]) as f64
                    / 100.0;
                let y = i32::from_le_bytes([
                    gps_data[off + 20],
                    gps_data[off + 21],
                    gps_data[off + 22],
                    gps_data[off + 23],
                ]) as f64
                    / 100.0;
                let z = i32::from_le_bytes([
                    gps_data[off + 24],
                    gps_data[off + 25],
                    gps_data[off + 26],
                    gps_data[off + 27],
                ]) as f64
                    / 100.0;
                [x, y, z]
            })
            .collect()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Create a minimal 56-byte GPS NAV-SOL record with the given timecode.
    fn make_gps_record(timecode: i32) -> Vec<u8> {
        let mut record = vec![0u8; 56];
        record[0..4].copy_from_slice(&timecode.to_le_bytes());
        record[14] = 3; // GPS fix type (3D)
        let ecef_x: i32 = 637_813_700; // ~6378137m in cm
        record[16..20].copy_from_slice(&ecef_x.to_le_bytes());
        record[20..24].copy_from_slice(&0i32.to_le_bytes());
        record[24..28].copy_from_slice(&0i32.to_le_bytes());
        record[28..32].copy_from_slice(&100u32.to_le_bytes()); // pos acc 1m
        record[44..48].copy_from_slice(&50u32.to_le_bytes()); // vel acc 0.5 m/s
        record[48..50].copy_from_slice(&150u16.to_le_bytes()); // pDOP 1.50
        record[51] = 12; // 12 satellites
        record
    }

    #[test]
    fn test_no_fix_record_is_position_unknown() {
        // All-zero ECEF (gpsFix 0, numSV 0): NaN position, everything else as written.
        let mut nofix = make_gps_record(0);
        nofix[14] = 0;
        nofix[16..28].fill(0);
        nofix[51] = 0;
        let mut moving = make_gps_record(40);
        moving[40..44].copy_from_slice(&1000i32.to_le_bytes());
        let mut later = moving.clone();
        later[0..4].copy_from_slice(&80i32.to_le_bytes());
        let data = [nofix, moving, later].concat();
        let ch = decode_gps(&data, 0).unwrap().unwrap();
        assert!(ch.latitude[0].is_nan() && ch.longitude[0].is_nan() && ch.altitude[0].is_nan());
        assert_eq!(ch.timecodes, vec![0, 40, 80]);
        assert_eq!(ch.fix[0], 0.0);
        assert_eq!(ch.satellites[0], 0.0);
        assert_eq!(ch.speed[0], 0.0);
        // The next record has a real position again.
        assert!(ch.latitude[1].abs() < 1e-9 && ch.altitude[1].abs() < 1e-6);
        // Differences touching the unknown heading are NaN for it and the
        // next record only; speed-based inline acceleration is unaffected.
        assert!(ch.yaw_rate[0] == 0.0 && ch.yaw_rate[1].is_nan() && ch.yaw_rate[2] == 0.0);
        assert!(ch.lateral_acc[1].is_nan() && ch.lateral_acc[2] == 0.0);
        assert!(ch.inline_acc.iter().all(|v| v.is_finite()));
    }

    #[test]
    fn test_decode_gps_empty_returns_none() {
        let result = decode_gps(&[], 0).unwrap();
        assert!(result.is_none());
    }

    #[test]
    fn test_decode_gps_invalid_length_returns_error() {
        let data = vec![0u8; 57];
        let result = decode_gps(&data, 0);
        assert!(result.is_err());
        let err = result.unwrap_err();
        assert!(
            err.to_string().contains("not a multiple of 56"),
            "error was: {}",
            err
        );
    }

    #[test]
    fn test_decode_gps_invalid_length_55() {
        let data = vec![0u8; 55];
        assert!(decode_gps(&data, 0).is_err());
    }

    #[test]
    fn test_decode_gps_single_record() {
        let record = make_gps_record(1000);
        let result = decode_gps(&record, 0).unwrap().unwrap();
        assert_eq!(result.timecodes.len(), 1);
        assert_eq!(result.timecodes[0], 1000);
        assert_eq!(result.speed.len(), 1);
        assert_eq!(result.latitude.len(), 1);
        assert_eq!(result.longitude.len(), 1);
        assert_eq!(result.altitude.len(), 1);
        assert_eq!(result.satellites.len(), 1);
        assert_eq!(result.fix.len(), 1);
        assert_eq!(result.pdop.len(), 1);
        assert_eq!(result.position_accuracy.len(), 1);
        assert_eq!(result.velocity_accuracy.len(), 1);
        assert_eq!(result.inline_acc.len(), 1);
        assert_eq!(result.lateral_acc.len(), 1);
        assert_eq!(result.yaw_rate.len(), 1);
    }

    #[test]
    fn test_decode_gps_single_record_values() {
        let record = make_gps_record(5000);
        let result = decode_gps(&record, 1000).unwrap().unwrap();
        assert_eq!(result.timecodes[0], 4000);
        assert!(result.speed[0].abs() < 0.01);
        assert_eq!(result.satellites[0], 12.0);
        assert_eq!(result.fix[0], 3.0);
        assert!((result.pdop[0] - 1.50).abs() < 0.01);
        assert!((result.position_accuracy[0] - 1.0).abs() < 0.01);
        assert!((result.velocity_accuracy[0] - 0.5).abs() < 0.01);
    }

    #[test]
    fn test_decode_gps_two_records() {
        let mut data = make_gps_record(1000);
        data.extend_from_slice(&make_gps_record(2000));
        let result = decode_gps(&data, 0).unwrap().unwrap();
        assert_eq!(result.timecodes.len(), 2);
        assert_eq!(result.timecodes[0], 1000);
        assert_eq!(result.timecodes[1], 2000);
    }

    #[test]
    fn test_decode_gps_time_offset_applied() {
        let data = make_gps_record(5000);
        let result = decode_gps(&data, 3000).unwrap().unwrap();
        assert_eq!(result.timecodes[0], 2000);
    }

    #[test]
    fn test_fix_timecodes_monotonic() {
        let mut tcs = vec![100, 200, 300, 400];
        fix_timecodes(&mut tcs);
        assert_eq!(tcs, vec![100, 200, 300, 400]);
    }

    #[test]
    fn test_fix_timecodes_true_rollover_advances_one_band() {
        // A backwards step of ~65536 IS a 16-bit rollover: advance one band.
        let mut tcs = vec![65440, 65480, 65520, 24, 64];
        fix_timecodes(&mut tcs);
        assert_eq!(tcs, vec![65440, 65480, 65520, 65560, 65600]);
    }

    #[test]
    fn test_fix_timecodes_replayed_block_is_not_a_rollover() {
        // A logger that re-emits a block of records steps time backwards by the
        // block duration. The old any-decrease rule added 65536ms here and
        // inflated every later sample; the true times must be reproduced.
        let mut tcs = vec![1000, 1040, 1080, 1000, 1040, 1080, 1120];
        fix_timecodes(&mut tcs);
        assert_eq!(tcs, vec![1000, 1040, 1080, 1000, 1040, 1080, 1120]);
    }

    #[test]
    fn test_fix_timecodes_seam_jitter_is_not_a_rollover() {
        // Small out-of-order jitter at a buffer-block seam.
        let mut tcs = vec![100, 200, 160, 240, 280];
        fix_timecodes(&mut tcs);
        assert_eq!(tcs, vec![100, 200, 160, 240, 280]);
    }

    #[test]
    fn test_fix_timecodes_straggler_after_rollover_resolves_pre_wrap() {
        // A record from just before a rollover, arriving just after it, must
        // land at its true pre-wrap time rather than a whole band later.
        let mut tcs = vec![65500, 65530, 20, 65510, 50];
        fix_timecodes(&mut tcs);
        assert_eq!(tcs, vec![65500, 65530, 65556, 65510, 65586]);
    }

    #[test]
    fn test_fix_timecodes_zero_dropout_record_absorbed() {
        // A single all-zero record wedged into a clean stream must not shift
        // the records after it: the next real sample re-locks to its true time.
        let mut tcs = vec![66063, 66103, 66143, 0, 66183, 66223];
        fix_timecodes(&mut tcs);
        assert_eq!(tcs[4], 66183);
        assert_eq!(tcs[5], 66223);
    }

    #[test]
    fn test_fix_timecodes_upper_bits_garbage_reconstructs_from_low_16() {
        // Upper 16 bits corrupted arbitrarily; the low 16 carry a clean 40ms
        // cadence. Reconstruction must trust only the low bits.
        let truth: Vec<i32> = (0..8).map(|i| 500 + i * 40).collect();
        let mut tcs: Vec<i32> = truth
            .iter()
            .enumerate()
            .map(|(i, &t)| (t & 65535) + if i % 3 == 2 { 65536 * 7 } else { 0 })
            .collect();
        fix_timecodes(&mut tcs);
        assert_eq!(tcs, truth);
    }

    #[test]
    fn test_fix_timecodes_clean_stream_with_large_gap_untouched() {
        // A legitimate forward gap larger than the 32768ms half-range must be
        // preserved: a monotonic stream is never reconstructed.
        let mut tcs = vec![1000, 1040, 200_000, 200_040];
        fix_timecodes(&mut tcs);
        assert_eq!(tcs, vec![1000, 1040, 200_000, 200_040]);
    }

    #[test]
    fn test_fix_timecodes_single() {
        let mut tcs = vec![100];
        fix_timecodes(&mut tcs);
        assert_eq!(tcs, vec![100]);
    }

    #[test]
    fn test_fix_timecodes_empty() {
        let mut tcs: Vec<i32> = vec![];
        fix_timecodes(&mut tcs);
        assert!(tcs.is_empty());
    }
}
