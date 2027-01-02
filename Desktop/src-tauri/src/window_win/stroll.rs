use super::geometry::{select_best_work_area, WorkArea};

/// Output emitted by `AutonomousStrollController::tick`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum StrollStep {
    Idle,
    MoveTo {
        x: i32,
        y: i32,
        facing_left: bool,
        bounced_side: Option<&'static str>,
    },
    Stopped {
        x: i32,
        y: i32,
    },
}

/// Minimum idle cooldown between autonomous stroll evaluations (2 minutes).
pub const STROLL_COOLDOWN_MIN_MS: u64 = 120_000;
/// Random extra cooldown window added on top of `STROLL_COOLDOWN_MIN_MS` (up to 4 minutes total).
pub const STROLL_COOLDOWN_SPAN_MS: u64 = 120_000;
/// Probability of actually starting a stroll once the idle cooldown elapses (~25%).
pub const STROLL_TRIGGER_PROBABILITY: f64 = 0.25;

/// Pure, testable 2D autonomous desktop strolling controller with 4-border bounce reflection.
/// Runs only when the pet is awake, undocked, unpaused, and idle (all popovers/panels closed).
#[derive(Debug, Clone)]
pub struct AutonomousStrollController {
    active: bool,
    sub_x: f64,
    sub_y: f64,
    vx: f64,
    vy: f64,
    remaining_ms: u64,
    idle_cooldown_ms: u64,
    last_tick_ms: u64,
    rng_state: u64,
}

impl Default for AutonomousStrollController {
    fn default() -> Self {
        Self {
            active: false,
            sub_x: 0.0,
            sub_y: 0.0,
            vx: 0.0,
            vy: 0.0,
            remaining_ms: 0,
            idle_cooldown_ms: STROLL_COOLDOWN_MIN_MS,
            last_tick_ms: 0,
            rng_state: 0x9E37_79B9_7F4A_7C15,
        }
    }
}

impl AutonomousStrollController {
    pub fn is_active(&self) -> bool {
        self.active
    }

    pub fn idle_cooldown_ms(&self) -> u64 {
        self.idle_cooldown_ms
    }

    pub fn pause_and_reset_cooldown(&mut self, cooldown_ms: u64) -> bool {
        let was_active = self.active;
        self.active = false;
        self.remaining_ms = 0;
        self.idle_cooldown_ms = cooldown_ms.max(8_000);
        was_active
    }

    fn next_idle_cooldown_ms(&mut self) -> u64 {
        STROLL_COOLDOWN_MIN_MS + ((self.next_unit_f64() * (STROLL_COOLDOWN_SPAN_MS as f64)) as u64)
    }

    fn next_unit_f64(&mut self) -> f64 {
        let mut x = self.rng_state;
        x ^= x >> 12;
        x ^= x << 25;
        x ^= x >> 27;
        self.rng_state = x;
        let v = x.wrapping_mul(0x2545_F491_4F6C_DD1D);
        ((v >> 11) as f64) / ((1u64 << 53) as f64)
    }

    /// Starts a stroll immediately (used internally after cooldown or in tests).
    pub fn start_stroll(&mut self, origin: (i32, i32), now_ms: u64, scale_factor: f64) {
        let scale = if scale_factor.is_finite() && scale_factor > 0.0 {
            scale_factor
        } else {
            1.0
        };
        let speed = 68.0 * scale;
        let angle = (self.next_unit_f64() - 0.5) * 0.85
            + if self.next_unit_f64() < 0.5 {
                0.0
            } else {
                std::f64::consts::PI
            };
        self.active = true;
        self.sub_x = f64::from(origin.0);
        self.sub_y = f64::from(origin.1);
        self.vx = angle.cos() * speed;
        self.vy = angle.sin() * speed * 0.45;
        self.remaining_ms = 4_800 + ((self.next_unit_f64() * 3_400.0) as u64);
        self.last_tick_ms = now_ms;
    }

    pub fn tick(
        &mut self,
        can_stroll: bool,
        win_origin: (i32, i32),
        win_size: (i32, i32),
        areas: &[WorkArea],
        scale_factor: f64,
        now_ms: u64,
    ) -> StrollStep {
        if self.last_tick_ms == 0 {
            self.last_tick_ms = now_ms;
        }
        let dt_ms = now_ms.saturating_sub(self.last_tick_ms).clamp(1, 120);
        self.last_tick_ms = now_ms;

        if !can_stroll {
            if self.active {
                self.active = false;
                self.remaining_ms = 0;
                self.idle_cooldown_ms = self.next_idle_cooldown_ms();
                return StrollStep::Stopped {
                    x: win_origin.0,
                    y: win_origin.1,
                };
            }
            return StrollStep::Idle;
        }

        if !self.active {
            if self.idle_cooldown_ms <= dt_ms {
                if self.next_unit_f64() < STROLL_TRIGGER_PROBABILITY {
                    self.start_stroll(win_origin, now_ms, scale_factor);
                } else {
                    self.idle_cooldown_ms = self.next_idle_cooldown_ms();
                    return StrollStep::Idle;
                }
            } else {
                self.idle_cooldown_ms = self.idle_cooldown_ms.saturating_sub(dt_ms);
                return StrollStep::Idle;
            }
        }

        if self.remaining_ms <= dt_ms {
            self.active = false;
            self.remaining_ms = 0;
            self.idle_cooldown_ms = self.next_idle_cooldown_ms();
            return StrollStep::Stopped {
                x: self.sub_x.round() as i32,
                y: self.sub_y.round() as i32,
            };
        }
        self.remaining_ms = self.remaining_ms.saturating_sub(dt_ms);

        let dt_sec = (dt_ms as f64) / 1000.0;
        self.sub_x += self.vx * dt_sec;
        self.sub_y += self.vy * dt_sec;

        let mut bounced_side: Option<&'static str> = None;
        if let Some(area) = select_best_work_area(
            self.sub_x.round() as i32,
            self.sub_y.round() as i32,
            win_size.0,
            win_size.1,
            areas,
        ) {
            let min_x = f64::from(area.left);
            let max_x = f64::from(area.right.saturating_sub(win_size.0).max(area.left));
            let min_y = f64::from(area.top);
            let max_y = f64::from(area.bottom.saturating_sub(win_size.1).max(area.top));

            if self.sub_x <= min_x {
                self.sub_x = min_x;
                self.vx = self.vx.abs().max(48.0);
                bounced_side = Some("left");
            } else if self.sub_x >= max_x {
                self.sub_x = max_x;
                self.vx = -(self.vx.abs().max(48.0));
                bounced_side = Some("right");
            }

            if self.sub_y <= min_y {
                self.sub_y = min_y;
                self.vy = self.vy.abs().max(16.0);
                if bounced_side.is_none() {
                    bounced_side = Some("top");
                }
            } else if self.sub_y >= max_y {
                self.sub_y = max_y;
                self.vy = -(self.vy.abs().max(16.0));
                if bounced_side.is_none() {
                    bounced_side = Some("bottom");
                }
            }
        }

        StrollStep::MoveTo {
            x: self.sub_x.round() as i32,
            y: self.sub_y.round() as i32,
            facing_left: self.vx < 0.0,
            bounced_side,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::window_win::geometry::{RectI32, PET_WINDOW_HEIGHT, PET_WINDOW_WIDTH};

    #[test]
    fn autonomous_stroll_moves_reflects_on_bounds_and_pauses_cleanly() {
        let work = [RectI32::new(0, 0, 1000, 800)];
        let mut stroll = AutonomousStrollController::default();

        stroll.start_stroll((2, 200), 1000, 1.0);
        stroll.vx = -120.0;
        stroll.vy = 20.0;
        let step = stroll.tick(
            true,
            (2, 200),
            (PET_WINDOW_WIDTH, PET_WINDOW_HEIGHT),
            &work,
            1.0,
            1050,
        );
        match step {
            StrollStep::MoveTo {
                x,
                facing_left,
                bounced_side,
                ..
            } => {
                assert_eq!(x, 0);
                assert!(!facing_left, "should reflect rightward after hitting left edge");
                assert_eq!(bounced_side, Some("left"));
            }
            other => panic!("expected MoveTo bounce, got {other:?}"),
        }

        let stop_step = stroll.tick(
            false,
            (10, 200),
            (PET_WINDOW_WIDTH, PET_WINDOW_HEIGHT),
            &work,
            1.0,
            1080,
        );
        assert!(matches!(stop_step, StrollStep::Stopped { .. }));
        assert!(!stroll.is_active());
    }

    #[test]
    fn autonomous_stroll_respects_long_cooldown_and_low_probability() {
        let work = [RectI32::new(0, 0, 1920, 1040)];
        let mut stroll = AutonomousStrollController::default();

        assert!(stroll.idle_cooldown_ms() >= STROLL_COOLDOWN_MIN_MS);

        let early = stroll.tick(
            true,
            (400, 300),
            (PET_WINDOW_WIDTH, PET_WINDOW_HEIGHT),
            &work,
            1.0,
            1_050,
        );
        assert_eq!(early, StrollStep::Idle);
        assert!(!stroll.is_active());

        let mut triggered = 0usize;
        let mut missed = 0usize;
        let mut now_ms = 10_000u64;
        for _ in 0..400 {
            stroll.active = false;
            stroll.idle_cooldown_ms = 10;
            now_ms += 50;
            let step = stroll.tick(
                true,
                (400, 300),
                (PET_WINDOW_WIDTH, PET_WINDOW_HEIGHT),
                &work,
                1.0,
                now_ms,
            );
            if matches!(step, StrollStep::MoveTo { .. }) {
                triggered += 1;
            } else {
                missed += 1;
                assert!(stroll.idle_cooldown_ms() >= STROLL_COOLDOWN_MIN_MS);
                assert!(
                    stroll.idle_cooldown_ms() <= STROLL_COOLDOWN_MIN_MS + STROLL_COOLDOWN_SPAN_MS
                );
            }
        }
        assert!(
            triggered >= 60 && triggered <= 150,
            "expected ~25% stroll trigger rate out of 400 rolls, got {triggered} triggers / {missed} misses"
        );
        assert!(missed > triggered * 2);
    }
}
