pub mod calibration;
pub mod filter;
pub mod packet;
pub mod tracker;

use std::os::raw::c_char;
use std::slice;
use std::str;

use calibration::{compute_resting_stats, CalStatus, CalibrationEngine};
use packet::{parse_packet_line, ParsedPacket};
use tracker::{TrackOutput, Tracker, TrackerConfig};

#[no_mangle]
pub unsafe extern "C" fn am_parse_line(
    line_ptr: *const c_char,
    line_len: usize,
    out: *mut ParsedPacket,
) -> i32 {
    if line_ptr.is_null() || out.is_null() {
        return 0;
    }
    let bytes = slice::from_raw_parts(line_ptr as *const u8, line_len);
    let Ok(s) = str::from_utf8(bytes) else {
        return 0;
    };
    let Some(pkt) = parse_packet_line(s) else {
        return 0;
    };
    *out = pkt;
    1
}

#[no_mangle]
pub extern "C" fn am_tracker_new() -> *mut Tracker {
    Box::into_raw(Box::new(Tracker::new()))
}

#[no_mangle]
pub unsafe extern "C" fn am_tracker_free(ptr: *mut Tracker) {
    if !ptr.is_null() {
        drop(Box::from_raw(ptr));
    }
}

#[no_mangle]
pub unsafe extern "C" fn am_tracker_reset(ptr: *mut Tracker) {
    if let Some(tracker) = ptr.as_mut() {
        tracker.reset();
    }
}

#[no_mangle]
pub unsafe extern "C" fn am_tracker_process_line(
    ptr: *mut Tracker,
    line_ptr: *const c_char,
    line_len: usize,
    now_s: f64,
    cfg: *const TrackerConfig,
    out: *mut TrackOutput,
) -> i32 {
    let (Some(tracker), Some(cfg_ref), Some(out_ref)) = (ptr.as_mut(), cfg.as_ref(), out.as_mut())
    else {
        return 0;
    };
    if line_ptr.is_null() {
        return 0;
    }
    let bytes = slice::from_raw_parts(line_ptr as *const u8, line_len);
    let Ok(s) = str::from_utf8(bytes) else {
        return 0;
    };
    let Some(pkt) = parse_packet_line(s) else {
        return 0;
    };
    *out_ref = tracker.process(&pkt, now_s, cfg_ref);
    1
}

#[no_mangle]
pub unsafe extern "C" fn am_tracker_process_packet(
    ptr: *mut Tracker,
    pkt: *const ParsedPacket,
    now_s: f64,
    cfg: *const TrackerConfig,
    out: *mut TrackOutput,
) -> i32 {
    let (Some(tracker), Some(pkt_ref), Some(cfg_ref), Some(out_ref)) =
        (ptr.as_mut(), pkt.as_ref(), cfg.as_ref(), out.as_mut())
    else {
        return 0;
    };
    *out_ref = tracker.process(pkt_ref, now_s, cfg_ref);
    1
}

#[no_mangle]
pub extern "C" fn am_cal_new(speed: f64, smoothing: f64) -> *mut CalibrationEngine {
    Box::into_raw(Box::new(CalibrationEngine::new(speed, smoothing)))
}

#[no_mangle]
pub unsafe extern "C" fn am_cal_free(ptr: *mut CalibrationEngine) {
    if !ptr.is_null() {
        drop(Box::from_raw(ptr));
    }
}

#[no_mangle]
pub unsafe extern "C" fn am_cal_set_tuning(
    ptr: *mut CalibrationEngine,
    speed: f64,
    smoothing: f64,
    invert_x: i32,
    invert_y: i32,
) {
    if let Some(cal) = ptr.as_mut() {
        cal.set_tuning(speed, smoothing, invert_x != 0, invert_y != 0);
    }
}

#[no_mangle]
pub unsafe extern "C" fn am_cal_retry_step(ptr: *mut CalibrationEngine, now_s: f64) {
    if let Some(cal) = ptr.as_mut() {
        cal.retry_step(now_s);
    }
}

#[no_mangle]
pub unsafe extern "C" fn am_cal_confirm_step(ptr: *mut CalibrationEngine, now_s: f64) {
    if let Some(cal) = ptr.as_mut() {
        cal.confirm_step(now_s);
    }
}

#[no_mangle]
pub unsafe extern "C" fn am_cal_mark_target_hit(ptr: *mut CalibrationEngine) {
    if let Some(cal) = ptr.as_mut() {
        cal.mark_target_hit();
    }
}

#[no_mangle]
pub unsafe extern "C" fn am_cal_tick(
    ptr: *mut CalibrationEngine,
    now_s: f64,
    status_out: *mut CalStatus,
) -> i32 {
    let (Some(cal), Some(out)) = (ptr.as_mut(), status_out.as_mut()) else {
        return 0;
    };
    *out = cal.tick(now_s);
    1
}

#[no_mangle]
pub unsafe extern "C" fn am_cal_feed_line(
    ptr: *mut CalibrationEngine,
    line_ptr: *const c_char,
    line_len: usize,
    now_s: f64,
    status_out: *mut CalStatus,
) -> i32 {
    let (Some(cal), Some(out)) = (ptr.as_mut(), status_out.as_mut()) else {
        return 0;
    };
    if line_ptr.is_null() {
        return 0;
    }
    let bytes = slice::from_raw_parts(line_ptr as *const u8, line_len);
    let Ok(s) = str::from_utf8(bytes) else {
        return 0;
    };
    let Some(pkt) = parse_packet_line(s) else {
        return 0;
    };
    *out = cal.feed_packet(&pkt, now_s);
    1
}

/// Computes trimmed-mean 3D resting offset and radial deadzone from flat [x, y, z, ...] f64 array.
#[no_mangle]
pub unsafe extern "C" fn am_compute_resting_stats(
    samples_ptr: *const f64,
    count: usize,
    is_v2: i32,
    out_offset: *mut f64,
    out_deadzone: *mut f64,
) -> i32 {
    if samples_ptr.is_null() || out_offset.is_null() || out_deadzone.is_null() || count == 0 {
        return 0;
    }
    let flat = slice::from_raw_parts(samples_ptr, count * 3);
    let mut vecs = Vec::with_capacity(count);
    for chunk in flat.chunks_exact(3) {
        vecs.push([chunk[0], chunk[1], chunk[2]]);
    }
    let (off, dz) = compute_resting_stats(&vecs, is_v2 != 0);
    let off_out = slice::from_raw_parts_mut(out_offset, 3);
    off_out.copy_from_slice(&off);
    *out_deadzone = dz;
    1
}
