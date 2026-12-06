use std::f64::consts::PI;

/// Adaptive One Euro Filter for tremor suppression without fast-sweep lag.
#[derive(Debug, Clone)]
pub struct OneEuroFilter {
    d_cutoff: f64,
    x_prev: Option<f64>,
    dx_prev: f64,
}

impl OneEuroFilter {
    pub fn new(d_cutoff: f64) -> Self {
        Self {
            d_cutoff,
            x_prev: None,
            dx_prev: 0.0,
        }
    }

    #[inline]
    fn alpha(dt: f64, cutoff: f64) -> f64 {
        let r = 2.0 * PI * cutoff * dt;
        r / (r + 1.0)
    }

    pub fn filter(&mut self, x: f64, dt: f64, min_cutoff: f64, beta: f64) -> f64 {
        let Some(prev_x) = self.x_prev else {
            self.x_prev = Some(x);
            self.dx_prev = 0.0;
            return x;
        };

        let dt = dt.clamp(0.002, 0.08);
        let edx = (x - prev_x) / dt;
        let a_d = Self::alpha(dt, self.d_cutoff);
        let dx = a_d * edx + (1.0 - a_d) * self.dx_prev;

        let cutoff = (min_cutoff + beta * dx.abs()).max(0.05);
        let a = Self::alpha(dt, cutoff);
        let x_filtered = a * x + (1.0 - a) * prev_x;

        self.x_prev = Some(x_filtered);
        self.dx_prev = dx;
        x_filtered
    }

    pub fn reset(&mut self) {
        self.x_prev = None;
        self.dx_prev = 0.0;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn suppresses_high_freq_jitter_but_tracks_step() {
        let mut f = OneEuroFilter::new(1.0);
        let mut out = 0.0;
        for i in 0..40 {
            let jitter = if i % 2 == 0 { 1.0 } else { -1.0 };
            out = f.filter(jitter, 0.008, 0.8, 0.01);
        }
        assert!(out.abs() < 0.35, "jitter output too high: {out}");

        for _ in 0..30 {
            out = f.filter(100.0, 0.008, 0.8, 0.04);
        }
        assert!(out > 85.0, "step response too slow: {out}");
    }
}
