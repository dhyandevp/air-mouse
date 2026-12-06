use crate::filter::OneEuroFilter;
use crate::packet::ParsedPacket;

#[repr(C)]
#[derive(Debug, Clone, Copy)]
pub struct TrackerConfig {
    pub offset: [f64; 3],
    pub proj_x: [f64; 3],
    pub proj_y: [f64; 3],
    pub deadzone: f64,
    pub speed: f64,
    pub smoothing: f64,
    pub invert_x: i32,
    pub invert_y: i32,
}

impl Default for TrackerConfig {
    fn default() -> Self {
        Self {
            offset: [0.0, 0.0, 0.0],
            proj_x: [0.0, 0.0, -1.0],
            proj_y: [-1.0, 0.0, 0.0],
            deadzone: 1.2,
            speed: 3.0,
            smoothing: 0.05,
            invert_x: 0,
            invert_y: 0,
        }
    }
}

#[repr(C)]
#[derive(Debug, Clone, Copy, Default)]
pub struct TrackOutput {
    pub move_x: i32,
    pub move_y: i32,
    pub left: i32,
    pub right: i32,
    pub vel_x: f64,
    pub vel_y: f64,
    pub is_v2: i32,
}

#[inline]
pub(crate) fn dot3(a: [f64; 3], b: [f64; 3]) -> f64 {
    a[0] * b[0] + a[1] * b[1] + a[2] * b[2]
}

#[inline]
pub(crate) fn norm3(a: [f64; 3]) -> f64 {
    (a[0] * a[0] + a[1] * a[1] + a[2] * a[2]).sqrt()
}

pub struct Tracker {
    filter_x: OneEuroFilter,
    filter_y: OneEuroFilter,
    accum_x: f64,
    accum_y: f64,
    prev_t: Option<f64>,
    live_bias: [f64; 3],
    rate_ema: [f64; 3],
    jitter_ema: f64,
    still_elapsed: f64,
    quiet_elapsed: f64,
    last_mode_v2: Option<i32>,
}

impl Tracker {
    pub fn new() -> Self {
        Self {
            filter_x: OneEuroFilter::new(1.0),
            filter_y: OneEuroFilter::new(1.0),
            accum_x: 0.0,
            accum_y: 0.0,
            prev_t: None,
            live_bias: [0.0, 0.0, 0.0],
            rate_ema: [0.0, 0.0, 0.0],
            jitter_ema: 0.0,
            still_elapsed: 0.0,
            quiet_elapsed: 0.0,
            last_mode_v2: None,
        }
    }

    pub fn reset(&mut self) {
        self.filter_x.reset();
        self.filter_y.reset();
        self.accum_x = 0.0;
        self.accum_y = 0.0;
        self.prev_t = None;
        self.live_bias = [0.0, 0.0, 0.0];
        self.rate_ema = [0.0, 0.0, 0.0];
        self.jitter_ema = 0.0;
        self.still_elapsed = 0.0;
        self.quiet_elapsed = 0.0;
        self.last_mode_v2 = None;
    }

    pub fn process(&mut self, pkt: &ParsedPacket, now_s: f64, cfg: &TrackerConfig) -> TrackOutput {
        if self.last_mode_v2 != Some(pkt.is_v2) {
            self.reset();
            self.last_mode_v2 = Some(pkt.is_v2);
        }

        let host_dt = match self.prev_t {
            Some(t) => (now_s - t).clamp(0.002, 0.08),
            None => 0.01,
        };
        self.prev_t = Some(now_s);

        let dt_s = if pkt.is_v2 != 0 && pkt.dt_us > 0 {
            (pkt.dt_us as f64 / 1_000_000.0).clamp(0.002, 0.05)
        } else {
            host_dt
        };

        // Anti-slip click freeze from firmware: NEVER subtract offset from frozen zeros!
        if pkt.frozen != 0 {
            self.filter_x.reset();
            self.filter_y.reset();
            self.accum_x = 0.0;
            self.accum_y = 0.0;
            self.quiet_elapsed = 0.0;
            self.still_elapsed = 0.0;
            return TrackOutput {
                move_x: 0,
                move_y: 0,
                left: pkt.left,
                right: pkt.right,
                vel_x: 0.0,
                vel_y: 0.0,
                is_v2: pkt.is_v2,
            };
        }

        // Steady-rate thermal drift auto-zeroing:
        // Adapts live_bias only when gyro changes stay tiny and near resting bias.
        if pkt.left == 0 && pkt.right == 0 {
            let diff = norm3([
                pkt.gyro[0] - self.rate_ema[0],
                pkt.gyro[1] - self.rate_ema[1],
                pkt.gyro[2] - self.rate_ema[2],
            ]);
            for i in 0..3 {
                self.rate_ema[i] = self.rate_ema[i] * 0.90 + pkt.gyro[i] * 0.10;
            }
            self.jitter_ema = self.jitter_ema * 0.90 + diff * 0.10;

            let max_drift = if pkt.is_v2 != 0 { 6.0 } else { 2.0 };
            let jitter_limit = if pkt.is_v2 != 0 { 1.6 } else { 0.8 };
            let raw_offset_mag = norm3([
                pkt.gyro[0] - cfg.offset[0],
                pkt.gyro[1] - cfg.offset[1],
                pkt.gyro[2] - cfg.offset[2],
            ]);

            if diff < jitter_limit && self.jitter_ema < jitter_limit && raw_offset_mag < max_drift
            {
                self.still_elapsed += dt_s;
                if self.still_elapsed >= 0.55 {
                    let alpha = 0.018;
                    for i in 0..3 {
                        let target = pkt.gyro[i] - cfg.offset[i];
                        self.live_bias[i] = (self.live_bias[i] * (1.0 - alpha) + target * alpha)
                            .clamp(-max_drift, max_drift);
                    }
                }
            } else {
                self.still_elapsed = 0.0;
            }
        } else {
            self.still_elapsed = 0.0;
        }

        let v = [
            pkt.gyro[0] - cfg.offset[0] - self.live_bias[0],
            pkt.gyro[1] - cfg.offset[1] - self.live_bias[1],
            pkt.gyro[2] - cfg.offset[2] - self.live_bias[2],
        ];

        let x_flip = if cfg.invert_x != 0 { -1.0 } else { 1.0 };
        let y_flip = if cfg.invert_y != 0 { -1.0 } else { 1.0 };

        let (proj_x, proj_y) = if pkt.is_v2 != 0 {
            (cfg.proj_x, cfg.proj_y)
        } else {
            let px_xy = (cfg.proj_x[0] * cfg.proj_x[0] + cfg.proj_x[1] * cfg.proj_x[1]).sqrt();
            let py_xy = (cfg.proj_y[0] * cfg.proj_y[0] + cfg.proj_y[1] * cfg.proj_y[1]).sqrt();
            if px_xy < 0.2 || py_xy < 0.2 {
                ([1.0, 0.0, 0.0], [0.0, 1.0, 0.0])
            } else {
                (cfg.proj_x, cfg.proj_y)
            }
        };

        let vx = dot3(v, proj_x) * x_flip;
        let vy = dot3(v, proj_y) * y_flip;

        let dz = cfg.deadzone.max(0.0);
        let r = vx.hypot(vy);
        let (rx, ry) = if r <= dz || r == 0.0 {
            (0.0, 0.0)
        } else {
            let scale = (r - dz) / r;
            (vx * scale, vy * scale)
        };

        let unit_to_rate = if pkt.is_v2 != 0 { 28.0 } else { 100.0 };
        let rate_x = rx * unit_to_rate;
        let rate_y = ry * unit_to_rate;

        let (smooth_rate_x, smooth_rate_y) = if rx == 0.0 && ry == 0.0 {
            self.quiet_elapsed += dt_s;
            if self.quiet_elapsed >= 0.035 {
                self.filter_x.reset();
                self.filter_y.reset();
                if self.accum_x.abs() < 0.45 {
                    self.accum_x = 0.0;
                }
                if self.accum_y.abs() < 0.45 {
                    self.accum_y = 0.0;
                }
                (0.0, 0.0)
            } else if cfg.smoothing > 0.01 {
                let ratio = (cfg.smoothing / 0.8).clamp(0.0, 1.0);
                let min_cutoff = 3.5 - 3.15 * ratio;
                let beta = 0.08 - 0.074 * ratio;
                (
                    self.filter_x.filter(0.0, dt_s, min_cutoff, beta),
                    self.filter_y.filter(0.0, dt_s, min_cutoff, beta),
                )
            } else {
                (0.0, 0.0)
            }
        } else {
            self.quiet_elapsed = 0.0;
            if cfg.smoothing > 0.01 {
                let ratio = (cfg.smoothing / 0.8).clamp(0.0, 1.0);
                let min_cutoff = 3.5 - 3.15 * ratio;
                let beta = 0.08 - 0.074 * ratio;
                (
                    self.filter_x.filter(rate_x, dt_s, min_cutoff, beta),
                    self.filter_y.filter(rate_y, dt_s, min_cutoff, beta),
                )
            } else {
                (rate_x, rate_y)
            }
        };

        let disp_dt = if pkt.is_v2 != 0 { dt_s } else { 0.01 };
        let delta_x = (smooth_rate_x * disp_dt * cfg.speed).clamp(-180.0, 180.0);
        let delta_y = (smooth_rate_y * disp_dt * cfg.speed).clamp(-180.0, 180.0);

        self.accum_x += delta_x;
        self.accum_y += delta_y;

        let move_x = self.accum_x.trunc() as i32;
        let move_y = self.accum_y.trunc() as i32;
        self.accum_x -= move_x as f64;
        self.accum_y -= move_y as f64;

        TrackOutput {
            move_x,
            move_y,
            left: pkt.left,
            right: pkt.right,
            vel_x: smooth_rate_x * cfg.speed,
            vel_y: smooth_rate_y * cfg.speed,
            is_v2: pkt.is_v2,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn subpixel_v2_moves_smoothly_even_for_slow_rotation() {
        let mut tracker = Tracker::new();
        let cfg = TrackerConfig {
            offset: [0.0, 0.0, 0.0],
            proj_x: [0.0, 0.0, -1.0],
            proj_y: [-1.0, 0.0, 0.0],
            deadzone: 0.5,
            speed: 3.0,
            smoothing: 0.05,
            invert_x: 0,
            invert_y: 0,
        };
        let pkt = ParsedPacket {
            gyro: [0.0, 0.0, -1.5],
            left: 0,
            right: 0,
            dt_us: 8000,
            is_v2: 1,
            frozen: 0,
        };
        let mut total_x = 0;
        for i in 0..50 {
            let out = tracker.process(&pkt, i as f64 * 0.008, &cfg);
            total_x += out.move_x;
        }
        assert!(total_x > 25, "expected smooth positive X motion, got {total_x}");
    }

    #[test]
    fn frozen_click_does_not_inject_negative_offset() {
        let mut tracker = Tracker::new();
        let cfg = TrackerConfig {
            offset: [2.5, -1.2, 3.0],
            ..TrackerConfig::default()
        };
        let frozen_pkt = ParsedPacket {
            gyro: [0.0, 0.0, 0.0],
            left: 1,
            right: 0,
            dt_us: 8000,
            is_v2: 1,
            frozen: 1,
        };
        for i in 0..20 {
            let out = tracker.process(&frozen_pkt, i as f64 * 0.008, &cfg);
            assert_eq!(out.move_x, 0);
            assert_eq!(out.move_y, 0);
            assert_eq!(out.left, 1);
        }
    }

    #[test]
    fn auto_zeros_steady_thermal_drift() {
        let mut tracker = Tracker::new();
        let cfg = TrackerConfig::default();
        // Constant 2.5 deg/s thermal drift above 1.2 deadzone
        let drift_pkt = ParsedPacket {
            gyro: [0.0, 0.0, -2.5],
            left: 0,
            right: 0,
            dt_us: 8000,
            is_v2: 1,
            frozen: 0,
        };
        let mut last = TrackOutput::default();
        for i in 0..350 {
            last = tracker.process(&drift_pkt, i as f64 * 0.008, &cfg);
        }
        assert_eq!(last.move_x, 0);
        assert_eq!(last.move_y, 0);
    }

    #[test]
    fn stops_dead_after_quiet_period() {
        let mut tracker = Tracker::new();
        let cfg = TrackerConfig::default();
        let move_pkt = ParsedPacket {
            gyro: [0.0, 0.0, -30.0],
            left: 0,
            right: 0,
            dt_us: 8000,
            is_v2: 1,
            frozen: 0,
        };
        for i in 0..20 {
            tracker.process(&move_pkt, i as f64 * 0.008, &cfg);
        }

        let stop_pkt = ParsedPacket {
            gyro: [0.0, 0.0, 0.1],
            left: 0,
            right: 0,
            dt_us: 8000,
            is_v2: 1,
            frozen: 0,
        };
        let mut last = TrackOutput::default();
        for i in 20..50 {
            last = tracker.process(&stop_pkt, i as f64 * 0.008, &cfg);
        }
        assert_eq!(last.move_x, 0);
        assert_eq!(last.move_y, 0);
        assert_eq!(last.vel_x, 0.0);
        assert_eq!(last.vel_y, 0.0);
    }

    #[test]
    fn legacy_packet_compat_moves_on_xy() {
        let mut tracker = Tracker::new();
        let cfg = TrackerConfig::default();
        let pkt = ParsedPacket {
            gyro: [4.0, -3.0, 0.0],
            left: 1,
            right: 0,
            dt_us: 10_000,
            is_v2: 0,
            frozen: 0,
        };
        let mut sum_x = 0;
        let mut sum_y = 0;
        for i in 0..10 {
            let out = tracker.process(&pkt, i as f64 * 0.01, &cfg);
            sum_x += out.move_x;
            sum_y += out.move_y;
            assert_eq!(out.left, 1);
        }
        assert!(sum_x > 0);
        assert!(sum_y < 0);
    }
}
