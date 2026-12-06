use crate::packet::ParsedPacket;
use crate::tracker::{dot3, norm3, Tracker, TrackerConfig};

#[repr(i32)]
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CalStage {
    RestZero = 0,
    HandBaseline = 1,
    SweepRight = 2,
    SweepLeft = 3,
    SweepUp = 4,
    SweepDown = 5,
    DiagonalVerify = 6,
    LiveMouseTest = 7,
    Done = 8,
}

#[repr(C)]
#[derive(Debug, Clone, Copy, Default)]
pub struct CalStatus {
    pub stage: i32,
    pub progress: f64,
    pub speed_mag: f64,
    pub sample_count: u32,
    pub is_v2: i32,
    /// 0=ok, 1=motion_during_rest, 2=left_not_opposite_right, 3=up_parallel_to_horiz, 4=down_not_opposite_up
    pub error_code: i32,
    pub has_packet: i32,
    pub can_confirm: i32,
    pub move_x: i32,
    pub move_y: i32,
    pub left: i32,
    pub right: i32,
    pub vel_x: f64,
    pub vel_y: f64,
    pub arena_x: f64,
    pub arena_y: f64,
    pub quadrants_mask: u32,
    pub test_travel_px: f64,
    pub target_hit: i32,
    pub offset: [f64; 3],
    pub proj_x: [f64; 3],
    pub proj_y: [f64; 3],
    pub deadzone: f64,
    pub raw_vec: [f64; 3],
}

pub fn compute_resting_stats(samples: &[[f64; 3]], is_v2: bool) -> ([f64; 3], f64) {
    if samples.is_empty() {
        return ([0.0, 0.0, 0.0], if is_v2 { 1.2 } else { 0.6 });
    }

    let n = samples.len();
    let trim = (n * 15) / 100;
    let mut offset = [0.0; 3];

    for axis in 0..3 {
        let mut vals: Vec<f64> = samples.iter().map(|s| s[axis]).collect();
        vals.sort_by(|a, b| a.total_cmp(b));
        let slice = if trim > 0 && n > 2 * trim {
            &vals[trim..n - trim]
        } else {
            &vals[..]
        };
        offset[axis] = slice.iter().sum::<f64>() / slice.len() as f64;
    }

    let dz = compute_radial_deadzone(samples, offset, is_v2, false);
    let round3 = |v: f64| (v * 1000.0).round() / 1000.0;
    (
        [round3(offset[0]), round3(offset[1]), round3(offset[2])],
        dz,
    )
}

fn compute_radial_deadzone(
    samples: &[[f64; 3]],
    offset: [f64; 3],
    is_v2: bool,
    in_hand: bool,
) -> f64 {
    if samples.is_empty() {
        return if is_v2 { 1.2 } else { 0.6 };
    }
    let n = samples.len();
    let trim = (n * 10) / 100;
    let mut radials: Vec<f64> = samples
        .iter()
        .map(|s| norm3([s[0] - offset[0], s[1] - offset[1], s[2] - offset[2]]))
        .collect();
    radials.sort_by(|a, b| a.total_cmp(b));
    let r_slice = if trim > 0 && n > 2 * trim {
        &radials[trim..n - trim]
    } else {
        &radials[..]
    };

    let mean_r = r_slice.iter().sum::<f64>() / r_slice.len() as f64;
    let var_r = r_slice
        .iter()
        .map(|r| (r - mean_r) * (r - mean_r))
        .sum::<f64>()
        / r_slice.len() as f64;
    let std_r = var_r.sqrt();

    let dz = if is_v2 {
        let min_dz = if in_hand { 1.0 } else { 0.8 };
        (mean_r + 1.6 * std_r).clamp(min_dz, 4.0)
    } else {
        let min_dz = if in_hand { 0.7 } else { 0.5 };
        (mean_r + 1.3 * std_r).clamp(min_dz, 3.0)
    };
    (dz * 100.0).round() / 100.0
}

fn normalize3(v: [f64; 3]) -> Option<[f64; 3]> {
    let n = norm3(v);
    if n < 1e-6 {
        None
    } else {
        Some([v[0] / n, v[1] / n, v[2] / n])
    }
}

pub struct CalibrationEngine {
    stage: CalStage,
    stage_start: Option<f64>,
    prev_t: Option<f64>,
    guard_until: f64,
    rest_samples: Vec<[f64; 3]>,
    hand_samples: Vec<[f64; 3]>,
    is_v2: bool,
    offset: [f64; 3],
    deadzone: f64,
    right_vec: [f64; 3],
    left_vec: [f64; 3],
    up_vec: [f64; 3],
    down_vec: [f64; 3],
    proj_x: [f64; 3],
    proj_y: [f64; 3],
    accum_vec: [f64; 3],
    peak_vec: [f64; 3],
    last_speed: f64,
    error_code: i32,
    speed: f64,
    smoothing: f64,
    invert_x: bool,
    invert_y: bool,
    verify_tracker: Tracker,
    live_tracker: Tracker,
    arena_x: f64,
    arena_y: f64,
    quadrants_mask: u32,
    test_travel_px: f64,
    target_hit: bool,
}

impl CalibrationEngine {
    pub fn new(speed: f64, smoothing: f64) -> Self {
        Self {
            stage: CalStage::RestZero,
            stage_start: None,
            prev_t: None,
            guard_until: 0.0,
            rest_samples: Vec::with_capacity(256),
            hand_samples: Vec::with_capacity(256),
            is_v2: true,
            offset: [0.0, 0.0, 0.0],
            deadzone: 1.2,
            right_vec: [0.0, 0.0, -1.0],
            left_vec: [0.0, 0.0, 1.0],
            up_vec: [1.0, 0.0, 0.0],
            down_vec: [-1.0, 0.0, 0.0],
            proj_x: [0.0, 0.0, -1.0],
            proj_y: [-1.0, 0.0, 0.0],
            accum_vec: [0.0, 0.0, 0.0],
            peak_vec: [0.0, 0.0, 0.0],
            last_speed: 0.0,
            error_code: 0,
            speed: speed.clamp(0.5, 8.0),
            smoothing: smoothing.clamp(0.0, 0.8),
            invert_x: false,
            invert_y: false,
            verify_tracker: Tracker::new(),
            live_tracker: Tracker::new(),
            arena_x: 0.0,
            arena_y: 0.0,
            quadrants_mask: 0,
            test_travel_px: 0.0,
            target_hit: false,
        }
    }

    pub fn set_tuning(&mut self, speed: f64, smoothing: f64, invert_x: bool, invert_y: bool) {
        self.speed = speed.clamp(0.5, 8.0);
        self.smoothing = smoothing.clamp(0.0, 0.8);
        self.invert_x = invert_x;
        self.invert_y = invert_y;
    }

    pub fn retry_step(&mut self, now_s: f64) {
        self.error_code = 0;
        self.accum_vec = [0.0, 0.0, 0.0];
        self.peak_vec = [0.0, 0.0, 0.0];
        self.guard_until = now_s + 0.4;
        self.stage_start = Some(now_s);
        match self.stage {
            CalStage::RestZero => {
                self.rest_samples.clear();
            }
            CalStage::HandBaseline => {
                self.hand_samples.clear();
            }
            CalStage::DiagonalVerify => {
                self.verify_tracker.reset();
                self.arena_x = 0.0;
                self.arena_y = 0.0;
                self.quadrants_mask = 0;
                self.test_travel_px = 0.0;
            }
            CalStage::LiveMouseTest => {
                self.live_tracker.reset();
                self.test_travel_px = 0.0;
                self.target_hit = false;
            }
            _ => {}
        }
    }

    fn target_travel(&self) -> f64 {
        if self.is_v2 {
            18.0 // degrees
        } else {
            24.0 // legacy units
        }
    }

    fn can_confirm_current(&self) -> bool {
        match self.stage {
            CalStage::RestZero => self.rest_samples.len() >= 60 && self.error_code == 0,
            CalStage::HandBaseline => self.hand_samples.len() >= 60,
            CalStage::SweepRight | CalStage::SweepLeft | CalStage::SweepUp | CalStage::SweepDown => {
                norm3(self.peak_vec) >= self.target_travel() * 0.85 && self.error_code == 0
            }
            CalStage::DiagonalVerify => {
                self.quadrants_mask != 0 || self.test_travel_px >= 40.0
            }
            CalStage::LiveMouseTest => true,
            CalStage::Done => false,
        }
    }

    pub fn confirm_step(&mut self, now_s: f64) {
        match self.stage {
            CalStage::RestZero => {
                if self.rest_samples.len() >= 30 {
                    let (off, dz) = compute_resting_stats(&self.rest_samples, self.is_v2);
                    self.offset = off;
                    self.deadzone = dz;
                    self.hand_samples.clear();
                    self.enter_stage(CalStage::HandBaseline, now_s, 0.5);
                }
            }
            CalStage::HandBaseline => {
                if self.hand_samples.len() >= 30 {
                    self.deadzone =
                        compute_radial_deadzone(&self.hand_samples, self.offset, self.is_v2, true);
                    self.enter_stage(CalStage::SweepRight, now_s, 0.45);
                }
            }
            CalStage::SweepRight => {
                if let Some(rv) = normalize3(self.peak_vec) {
                    if norm3(self.peak_vec) >= self.target_travel() * 0.5 {
                        self.right_vec = rv;
                        self.proj_x = rv;
                        self.enter_stage(CalStage::SweepLeft, now_s, 0.45);
                    }
                }
            }
            CalStage::SweepLeft => {
                if let Some(lv) = normalize3(self.peak_vec) {
                    if dot3(lv, self.right_vec) > -0.35 {
                        self.error_code = 2;
                        self.accum_vec = [0.0, 0.0, 0.0];
                        self.peak_vec = [0.0, 0.0, 0.0];
                        self.guard_until = now_s + 0.4;
                        return;
                    }
                    self.left_vec = lv;
                    let combined = [
                        self.right_vec[0] - self.left_vec[0],
                        self.right_vec[1] - self.left_vec[1],
                        self.right_vec[2] - self.left_vec[2],
                    ];
                    if let Some(px) = normalize3(combined) {
                        self.proj_x = px;
                        self.enter_stage(CalStage::SweepUp, now_s, 0.45);
                    }
                }
            }
            CalStage::SweepUp => {
                if let Some(uv) = normalize3(self.peak_vec) {
                    let dot_rx = dot3(uv, self.proj_x);
                    let up_ortho = [
                        uv[0] - self.proj_x[0] * dot_rx,
                        uv[1] - self.proj_x[1] * dot_rx,
                        uv[2] - self.proj_x[2] * dot_rx,
                    ];
                    if norm3(up_ortho) < 0.35 {
                        self.error_code = 3;
                        self.accum_vec = [0.0, 0.0, 0.0];
                        self.peak_vec = [0.0, 0.0, 0.0];
                        self.guard_until = now_s + 0.4;
                        return;
                    }
                    self.up_vec = uv;
                    self.enter_stage(CalStage::SweepDown, now_s, 0.45);
                }
            }
            CalStage::SweepDown => {
                if let Some(dv) = normalize3(self.peak_vec) {
                    let dot_rx = dot3(dv, self.proj_x);
                    let down_ortho = [
                        dv[0] - self.proj_x[0] * dot_rx,
                        dv[1] - self.proj_x[1] * dot_rx,
                        dv[2] - self.proj_x[2] * dot_rx,
                    ];
                    if norm3(down_ortho) < 0.35 {
                        self.error_code = 3;
                        self.accum_vec = [0.0, 0.0, 0.0];
                        self.peak_vec = [0.0, 0.0, 0.0];
                        self.guard_until = now_s + 0.4;
                        return;
                    }
                    if dot3(dv, self.up_vec) > -0.35 {
                        self.error_code = 4;
                        self.accum_vec = [0.0, 0.0, 0.0];
                        self.peak_vec = [0.0, 0.0, 0.0];
                        self.guard_until = now_s + 0.4;
                        return;
                    }
                    self.down_vec = dv;
                    // Down is +Y, Up is -Y -> combined vertical +Y vector = down - up
                    let combined_y = [
                        self.down_vec[0] - self.up_vec[0],
                        self.down_vec[1] - self.up_vec[1],
                        self.down_vec[2] - self.up_vec[2],
                    ];
                    let proj_rx = dot3(combined_y, self.proj_x);
                    let ortho_y = [
                        combined_y[0] - self.proj_x[0] * proj_rx,
                        combined_y[1] - self.proj_x[1] * proj_rx,
                        combined_y[2] - self.proj_x[2] * proj_rx,
                    ];
                    if let Some(py) = normalize3(ortho_y) {
                        self.proj_y = py;
                        self.verify_tracker.reset();
                        self.arena_x = 0.0;
                        self.arena_y = 0.0;
                        self.quadrants_mask = 0;
                        self.test_travel_px = 0.0;
                        self.enter_stage(CalStage::DiagonalVerify, now_s, 0.35);
                    }
                }
            }
            CalStage::DiagonalVerify => {
                self.live_tracker.reset();
                self.test_travel_px = 0.0;
                self.target_hit = false;
                self.enter_stage(CalStage::LiveMouseTest, now_s, 0.25);
            }
            CalStage::LiveMouseTest => {
                self.target_hit = true;
                self.stage = CalStage::Done;
            }
            CalStage::Done => {}
        }
    }

    pub fn mark_target_hit(&mut self) {
        if self.stage == CalStage::LiveMouseTest {
            self.target_hit = true;
            self.stage = CalStage::Done;
        }
    }

    fn enter_stage(&mut self, stage: CalStage, now_s: f64, guard_s: f64) {
        self.stage = stage;
        self.stage_start = Some(now_s);
        self.guard_until = now_s + guard_s;
        self.accum_vec = [0.0, 0.0, 0.0];
        self.peak_vec = [0.0, 0.0, 0.0];
        self.error_code = 0;
    }

    pub fn tick(&mut self, now_s: f64) -> CalStatus {
        self.status_snapshot(now_s, 0, 0, 0, 0, 0, 0.0, 0.0)
    }

    pub fn feed_packet(&mut self, pkt: &ParsedPacket, now_s: f64) -> CalStatus {
        let pkt_is_v2 = pkt.is_v2 != 0;
        if self.rest_samples.is_empty() && self.stage == CalStage::RestZero {
            self.is_v2 = pkt_is_v2;
        }

        let host_dt = match self.prev_t {
            Some(t) => (now_s - t).clamp(0.002, 0.08),
            None => 0.01,
        };
        self.prev_t = Some(now_s);

        let dt_s = if pkt_is_v2 && pkt.dt_us > 0 {
            (pkt.dt_us as f64 / 1_000_000.0).clamp(0.002, 0.05)
        } else {
            host_dt
        };

        let mut move_x = 0;
        let mut move_y = 0;
        let mut vel_x = 0.0;
        let mut vel_y = 0.0;

        match self.stage {
            CalStage::RestZero => {
                if pkt.frozen == 0 {
                    self.stage_start.get_or_insert(now_s);
                    self.rest_samples.push(pkt.gyro);

                    let n = self.rest_samples.len() as f64;
                    let mut mean = [0.0; 3];
                    for s in &self.rest_samples {
                        mean[0] += s[0] / n;
                        mean[1] += s[1] / n;
                        mean[2] += s[2] / n;
                    }
                    let dev = norm3([
                        pkt.gyro[0] - mean[0],
                        pkt.gyro[1] - mean[1],
                        pkt.gyro[2] - mean[2],
                    ]);
                    self.last_speed = dev;
                    let spike_thresh = if pkt_is_v2 { 8.0 } else { 4.0 };
                    if dev > spike_thresh && self.rest_samples.len() > 8 {
                        self.rest_samples.clear();
                        self.stage_start = Some(now_s);
                        self.error_code = 1;
                    } else if dev < spike_thresh * 0.5 {
                        self.error_code = 0;
                    }
                }
            }
            CalStage::HandBaseline => {
                if pkt.frozen == 0 && now_s >= self.guard_until {
                    let dev = norm3([
                        pkt.gyro[0] - self.offset[0],
                        pkt.gyro[1] - self.offset[1],
                        pkt.gyro[2] - self.offset[2],
                    ]);
                    self.last_speed = dev;
                    self.hand_samples.push(pkt.gyro);
                }
            }
            CalStage::SweepRight | CalStage::SweepLeft | CalStage::SweepUp | CalStage::SweepDown => {
                let v = [
                    pkt.gyro[0] - self.offset[0],
                    pkt.gyro[1] - self.offset[1],
                    pkt.gyro[2] - self.offset[2],
                ];
                let mag = if pkt.frozen != 0 { 0.0 } else { norm3(v) };
                self.last_speed = mag;

                if now_s >= self.guard_until && pkt.frozen == 0 && pkt.left == 0 && pkt.right == 0
                {
                    let disp_dt = if pkt_is_v2 { dt_s } else { 1.0 };
                    if mag > self.deadzone {
                        let scale = (mag - self.deadzone) / mag;
                        for i in 0..3 {
                            self.accum_vec[i] += v[i] * scale * disp_dt;
                        }
                        if norm3(self.accum_vec) > norm3(self.peak_vec) {
                            self.peak_vec = self.accum_vec;
                        }
                    }

                    // Validate direction live against earlier steps so user gets instant feedback
                    if norm3(self.peak_vec) >= self.target_travel() * 0.6 {
                        if let Some(dir) = normalize3(self.peak_vec) {
                            match self.stage {
                                CalStage::SweepLeft => {
                                    self.error_code = if dot3(dir, self.right_vec) > -0.35 {
                                        2
                                    } else {
                                        0
                                    };
                                }
                                CalStage::SweepUp => {
                                    let d = dot3(dir, self.proj_x);
                                    let ortho = [
                                        dir[0] - self.proj_x[0] * d,
                                        dir[1] - self.proj_x[1] * d,
                                        dir[2] - self.proj_x[2] * d,
                                    ];
                                    self.error_code = if norm3(ortho) < 0.35 { 3 } else { 0 };
                                }
                                CalStage::SweepDown => {
                                    let d = dot3(dir, self.proj_x);
                                    let ortho = [
                                        dir[0] - self.proj_x[0] * d,
                                        dir[1] - self.proj_x[1] * d,
                                        dir[2] - self.proj_x[2] * d,
                                    ];
                                    if norm3(ortho) < 0.35 {
                                        self.error_code = 3;
                                    } else if dot3(dir, self.up_vec) > -0.35 {
                                        self.error_code = 4;
                                    } else {
                                        self.error_code = 0;
                                    }
                                }
                                _ => self.error_code = 0,
                            }
                        }
                    }
                }
            }
            CalStage::DiagonalVerify => {
                if now_s >= self.guard_until {
                    let cfg = self.current_config();
                    let out = self.verify_tracker.process(pkt, now_s, &cfg);
                    vel_x = out.vel_x;
                    vel_y = out.vel_y;
                    self.last_speed = vel_x.hypot(vel_y);
                    self.test_travel_px += (out.move_x as f64).hypot(out.move_y as f64);

                    // Update sandboxed arena reticle in [-1.0, 1.0]
                    self.arena_x = (self.arena_x + (out.move_x as f64) / 140.0).clamp(-1.0, 1.0);
                    self.arena_y = (self.arena_y + (out.move_y as f64) / 110.0).clamp(-1.0, 1.0);

                    if self.arena_x < -0.35 && self.arena_y < -0.35 {
                        self.quadrants_mask |= 1 << 0; // Top-Left
                    }
                    if self.arena_x > 0.35 && self.arena_y < -0.35 {
                        self.quadrants_mask |= 1 << 1; // Top-Right
                    }
                    if self.arena_x < -0.35 && self.arena_y > 0.35 {
                        self.quadrants_mask |= 1 << 2; // Bottom-Left
                    }
                    if self.arena_x > 0.35 && self.arena_y > 0.35 {
                        self.quadrants_mask |= 1 << 3; // Bottom-Right
                    }
                }
            }
            CalStage::LiveMouseTest => {
                if now_s >= self.guard_until {
                    let cfg = self.current_config();
                    let out = self.live_tracker.process(pkt, now_s, &cfg);
                    move_x = out.move_x;
                    move_y = out.move_y;
                    vel_x = out.vel_x;
                    vel_y = out.vel_y;
                    self.last_speed = vel_x.hypot(vel_y);
                    self.test_travel_px += (move_x as f64).hypot(move_y as f64);
                }
            }
            CalStage::Done => {}
        }

        self.status_snapshot(
            now_s,
            1,
            move_x,
            move_y,
            pkt.left,
            pkt.right,
            vel_x,
            vel_y,
        )
    }

    fn current_config(&self) -> TrackerConfig {
        TrackerConfig {
            offset: self.offset,
            proj_x: self.proj_x,
            proj_y: self.proj_y,
            deadzone: self.deadzone,
            speed: self.speed,
            smoothing: self.smoothing,
            invert_x: if self.invert_x { 1 } else { 0 },
            invert_y: if self.invert_y { 1 } else { 0 },
        }
    }

    #[allow(clippy::too_many_arguments)]
    fn status_snapshot(
        &self,
        _now_s: f64,
        has_packet: i32,
        move_x: i32,
        move_y: i32,
        left: i32,
        right: i32,
        vel_x: f64,
        vel_y: f64,
    ) -> CalStatus {
        let progress = match self.stage {
            CalStage::RestZero => (self.rest_samples.len() as f64 / 120.0).clamp(0.0, 1.0),
            CalStage::HandBaseline => (self.hand_samples.len() as f64 / 120.0).clamp(0.0, 1.0),
            CalStage::SweepRight
            | CalStage::SweepLeft
            | CalStage::SweepUp
            | CalStage::SweepDown => (norm3(self.peak_vec) / self.target_travel()).clamp(0.0, 1.0),
            CalStage::DiagonalVerify => (self.quadrants_mask.count_ones() as f64 / 4.0).clamp(0.0, 1.0),
            CalStage::LiveMouseTest => (self.test_travel_px / 220.0).clamp(0.0, 1.0),
            CalStage::Done => 1.0,
        };

        let sample_count = match self.stage {
            CalStage::HandBaseline => self.hand_samples.len() as u32,
            _ => self.rest_samples.len() as u32,
        };

        let x_flip = if self.invert_x { -1.0 } else { 1.0 };
        let y_flip = if self.invert_y { -1.0 } else { 1.0 };

        CalStatus {
            stage: self.stage as i32,
            progress,
            speed_mag: self.last_speed,
            sample_count,
            is_v2: if self.is_v2 { 1 } else { 0 },
            error_code: self.error_code,
            has_packet,
            can_confirm: if self.can_confirm_current() { 1 } else { 0 },
            move_x,
            move_y,
            left,
            right,
            vel_x,
            vel_y,
            arena_x: self.arena_x,
            arena_y: self.arena_y,
            quadrants_mask: self.quadrants_mask,
            test_travel_px: self.test_travel_px,
            target_hit: if self.target_hit { 1 } else { 0 },
            offset: self.offset,
            proj_x: [
                (self.proj_x[0] * x_flip * 10000.0).round() / 10000.0,
                (self.proj_x[1] * x_flip * 10000.0).round() / 10000.0,
                (self.proj_x[2] * x_flip * 10000.0).round() / 10000.0,
            ],
            proj_y: [
                (self.proj_y[0] * y_flip * 10000.0).round() / 10000.0,
                (self.proj_y[1] * y_flip * 10000.0).round() / 10000.0,
                (self.proj_y[2] * y_flip * 10000.0).round() / 10000.0,
            ],
            deadzone: self.deadzone,
            raw_vec: self.accum_vec,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn send_n(cal: &mut CalibrationEngine, gyro: [f64; 3], n: usize, t: &mut f64) -> CalStatus {
        let mut st = cal.tick(*t);
        for _ in 0..n {
            st = cal.feed_packet(
                &ParsedPacket {
                    gyro,
                    left: 0,
                    right: 0,
                    dt_us: 8000,
                    is_v2: 1,
                    frozen: 0,
                },
                *t,
            );
            *t += 0.008;
        }
        st
    }

    #[test]
    fn eight_step_calibration_never_auto_skips_and_maps_axes() {
        let mut cal = CalibrationEngine::new(3.0, 0.05);
        let mut t = 0.0;

        // 1. RestZero (must NOT auto-advance even after 200 packets!)
        let st1 = send_n(&mut cal, [0.4, -0.2, 0.7], 200, &mut t);
        assert_eq!(st1.stage, CalStage::RestZero as i32);
        assert_eq!(st1.can_confirm, 1);
        cal.confirm_step(t);
        assert_eq!(cal.tick(t).stage, CalStage::HandBaseline as i32);

        // 2. HandBaseline (guard 0.5s + 150 packets)
        send_n(&mut cal, [0.4, -0.2, 0.7], 70, &mut t);
        let st2 = send_n(&mut cal, [0.6, -0.3, 0.9], 130, &mut t);
        assert_eq!(st2.stage, CalStage::HandBaseline as i32);
        assert_eq!(st2.can_confirm, 1);
        cal.confirm_step(t);
        assert_eq!(cal.tick(t).stage, CalStage::SweepRight as i32);

        // 3. SweepRight (rotated grip: gy=+30, gz=-30)
        send_n(&mut cal, [0.4, -0.2, 0.7], 60, &mut t);
        let st3 = send_n(&mut cal, [0.4, -0.2 + 30.0, 0.7 - 30.0], 95, &mut t);
        assert_eq!(st3.stage, CalStage::SweepRight as i32);
        assert_eq!(st3.can_confirm, 1);
        cal.confirm_step(t);
        assert_eq!(cal.tick(t).stage, CalStage::SweepLeft as i32);

        // 4. SweepLeft (gy=-30, gz=+30)
        send_n(&mut cal, [0.4, -0.2, 0.7], 60, &mut t);
        let st4 = send_n(&mut cal, [0.4, -0.2 - 30.0, 0.7 + 30.0], 95, &mut t);
        assert_eq!(st4.stage, CalStage::SweepLeft as i32);
        assert_eq!(st4.can_confirm, 1);
        cal.confirm_step(t);
        assert_eq!(cal.tick(t).stage, CalStage::SweepUp as i32);

        // 5. SweepUp (gx=+35)
        send_n(&mut cal, [0.4, -0.2, 0.7], 60, &mut t);
        let st5 = send_n(&mut cal, [0.4 + 35.0, -0.2, 0.7], 90, &mut t);
        assert_eq!(st5.stage, CalStage::SweepUp as i32);
        assert_eq!(st5.can_confirm, 1);
        cal.confirm_step(t);
        assert_eq!(cal.tick(t).stage, CalStage::SweepDown as i32);

        // 6. SweepDown (gx=-35)
        send_n(&mut cal, [0.4, -0.2, 0.7], 60, &mut t);
        let st6 = send_n(&mut cal, [0.4 - 35.0, -0.2, 0.7], 90, &mut t);
        assert_eq!(st6.stage, CalStage::SweepDown as i32);
        assert_eq!(st6.can_confirm, 1);
        cal.confirm_step(t);
        assert_eq!(cal.tick(t).stage, CalStage::DiagonalVerify as i32);

        // 7. DiagonalVerify moves sandboxed arena reticle without moving OS cursor
        send_n(&mut cal, [0.4, -0.2, 0.7], 50, &mut t);
        let st7 = send_n(&mut cal, [0.4 + 35.0, -0.2 + 30.0, 0.7 - 30.0], 45, &mut t);
        assert_eq!(st7.stage, CalStage::DiagonalVerify as i32);
        assert_eq!(st7.move_x, 0);
        assert_eq!(st7.move_y, 0);
        assert!(st7.arena_x > 0.35 && st7.arena_y < -0.35);
        assert!(st7.quadrants_mask & (1 << 1) != 0);
        cal.confirm_step(t);
        assert_eq!(cal.tick(t).stage, CalStage::LiveMouseTest as i32);

        // 8. LiveMouseTest outputs real OS cursor deltas
        send_n(&mut cal, [0.4, -0.2, 0.7], 40, &mut t);
        let st8 = send_n(&mut cal, [0.4, -0.2 + 25.0, 0.7 - 25.0], 20, &mut t);
        assert!(st8.move_x > 0);
        assert_eq!(st8.move_y, 0);
    }

    #[test]
    fn rejects_wrong_direction_in_left_and_up() {
        let mut cal = CalibrationEngine::new(3.0, 0.05);
        let mut t = 0.0;
        send_n(&mut cal, [0.0; 3], 150, &mut t);
        cal.confirm_step(t);
        send_n(&mut cal, [0.0; 3], 160, &mut t);
        cal.confirm_step(t);
        send_n(&mut cal, [0.0; 3], 60, &mut t);
        send_n(&mut cal, [0.0, 0.0, -30.0], 95, &mut t);
        cal.confirm_step(t);
        assert_eq!(cal.tick(t).stage, CalStage::SweepLeft as i32);

        // Sweep Right again when asked for Left!
        send_n(&mut cal, [0.0; 3], 60, &mut t);
        let st = send_n(&mut cal, [0.0, 0.0, -30.0], 95, &mut t);
        assert_eq!(st.error_code, 2);
        assert_eq!(st.can_confirm, 0);
        cal.confirm_step(t);
        assert_eq!(cal.tick(t).stage, CalStage::SweepLeft as i32);
    }
}
