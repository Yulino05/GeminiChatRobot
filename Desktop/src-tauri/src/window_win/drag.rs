use super::geometry::{
    clamp_window_across_monitors, has_adjacent_monitor_on_side, select_best_work_area, WorkArea,
    PET_WINDOW_HEIGHT, PET_WINDOW_WIDTH,
};

const MAGNET_SNAP_IN_PX: i32 = 26;
const MAGNET_BREAK_OUT_PX: i32 = 34;
const MAGNET_REARM_CLEAR_PX: i32 = 48;
pub const NATIVE_DRAG_THRESHOLD_PX: i32 = 5;
const UIPI_ARMED_IDLE_TIMEOUT_MS: u64 = 450;
const UIPI_DRAGGING_IDLE_TIMEOUT_MS: u64 = 1_200;
const LAND_COAST_MAX_MS: u64 = 135;
const LAND_COAST_MIN_VX: f64 = 1.6;
const SHAKE_FLIP_WINDOW_MS: u64 = 1_500;
const SHAKE_FLIP_MIN_SPEED: f64 = 6.0;
const SHAKE_FLIP_TRIGGER_COUNT: u32 = 5;

/// Action emitted on each 120Hz tick of `NativeDragController`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum NativeDragStep {
    /// No active drag or no window movement needed on this tick.
    Idle,
    /// Move the pet window to clamped physical coordinates `(x, y)` using `SWP_NOACTIVATE`.
    MoveTo(i32, i32),
    /// Drag ended cleanly after moving; persist final `(x, y)` to `prefs.json`.
    FinishedMoved(i32, i32),
    /// Armed drag ended before crossing the 5px threshold (e.g. a normal click/tap).
    CancelledUnmoved,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum NativeDragPhase {
    Inactive,
    Armed,
    Dragging,
    Coasting,
}

/// Pure, testable state machine for Win32 120Hz `GetCursorPos` + `GetAsyncKeyState(VK_LBUTTON)`
/// native window dragging under `WS_EX_NOACTIVATE`.
#[derive(Debug, Clone)]
pub struct NativeDragController {
    phase: NativeDragPhase,
    win_start: (i32, i32),
    mouse_start: (i32, i32),
    last_cursor: (i32, i32),
    last_win_pos: (i32, i32),
    win_size: (i32, i32),
    saw_button_down: bool,
    last_motion_ms: u64,
    last_poll_ms: u64,
    smooth_vx: f64,
    smooth_vy: f64,
    magnet_side: Option<&'static str>,
    broke_out_side: Option<&'static str>,
    shake_last_dir: i8,
    shake_flips: u32,
    shake_window_start_ms: u64,
    shake_dizzy_pending: bool,
    coast_x: f64,
    coast_y: f64,
    coast_vx: f64,
    coast_elapsed_ms: u64,
}

impl Default for NativeDragController {
    fn default() -> Self {
        Self {
            phase: NativeDragPhase::Inactive,
            win_start: (0, 0),
            mouse_start: (0, 0),
            last_cursor: (0, 0),
            last_win_pos: (0, 0),
            win_size: (PET_WINDOW_WIDTH, PET_WINDOW_HEIGHT),
            saw_button_down: false,
            last_motion_ms: 0,
            last_poll_ms: 0,
            smooth_vx: 0.0,
            smooth_vy: 0.0,
            magnet_side: None,
            broke_out_side: None,
            shake_last_dir: 0,
            shake_flips: 0,
            shake_window_start_ms: 0,
            shake_dizzy_pending: false,
            coast_x: 0.0,
            coast_y: 0.0,
            coast_vx: 0.0,
            coast_elapsed_ms: 0,
        }
    }
}

impl NativeDragController {
    pub fn is_active(&self) -> bool {
        !matches!(self.phase, NativeDragPhase::Inactive)
    }

    pub fn is_dragging(&self) -> bool {
        matches!(self.phase, NativeDragPhase::Dragging)
    }

    pub fn is_coasting(&self) -> bool {
        matches!(self.phase, NativeDragPhase::Coasting)
    }

    pub fn smoothed_velocity(&self) -> (f64, f64) {
        (self.smooth_vx, self.smooth_vy)
    }

    pub fn magnet_side(&self) -> Option<&'static str> {
        self.magnet_side
    }

    pub fn take_shake_dizzy(&mut self) -> bool {
        let pending = self.shake_dizzy_pending;
        self.shake_dizzy_pending = false;
        pending
    }

    pub fn arm(
        &mut self,
        win_origin: (i32, i32),
        win_size: (i32, i32),
        cursor: (i32, i32),
        left_button_down: bool,
        now_ms: u64,
    ) {
        self.phase = NativeDragPhase::Armed;
        self.win_start = win_origin;
        self.mouse_start = cursor;
        self.last_cursor = cursor;
        self.last_win_pos = win_origin;
        self.win_size = (win_size.0.max(1), win_size.1.max(1));
        self.saw_button_down = left_button_down;
        self.last_motion_ms = now_ms;
        self.last_poll_ms = now_ms;
        self.smooth_vx = 0.0;
        self.smooth_vy = 0.0;
        self.magnet_side = None;
        self.broke_out_side = None;
        self.shake_last_dir = 0;
        self.shake_flips = 0;
        self.shake_window_start_ms = now_ms;
        self.shake_dizzy_pending = false;
        self.coast_vx = 0.0;
        self.coast_elapsed_ms = 0;
    }

    pub fn cancel(&mut self) {
        self.phase = NativeDragPhase::Inactive;
        self.saw_button_down = false;
        self.magnet_side = None;
        self.broke_out_side = None;
        self.smooth_vx = 0.0;
        self.smooth_vy = 0.0;
        self.coast_vx = 0.0;
        self.coast_elapsed_ms = 0;
    }

    fn finish_or_coast(&mut self, was_dragging: bool, now_ms: u64) -> NativeDragStep {
        let final_pos = self.last_win_pos;
        let recently_moving = now_ms.saturating_sub(self.last_motion_ms) <= 60;
        if was_dragging
            && recently_moving
            && self.magnet_side.is_none()
            && self.smooth_vx.abs() >= LAND_COAST_MIN_VX
        {
            self.phase = NativeDragPhase::Coasting;
            self.coast_x = f64::from(final_pos.0);
            self.coast_y = f64::from(final_pos.1);
            self.coast_vx = self.smooth_vx.clamp(-36.0, 36.0);
            self.coast_elapsed_ms = 0;
            self.last_poll_ms = now_ms;
            self.saw_button_down = false;
            return NativeDragStep::Idle;
        }
        self.cancel();
        if was_dragging {
            NativeDragStep::FinishedMoved(final_pos.0, final_pos.1)
        } else {
            NativeDragStep::CancelledUnmoved
        }
    }

    pub fn poll(
        &mut self,
        cursor: (i32, i32),
        left_button_down: bool,
        areas: &[WorkArea],
        now_ms: u64,
    ) -> NativeDragStep {
        if !self.is_active() {
            return NativeDragStep::Idle;
        }

        let dt_ms = now_ms.saturating_sub(self.last_poll_ms).clamp(1, 50);
        self.last_poll_ms = now_ms;

        if matches!(self.phase, NativeDragPhase::Coasting) {
            self.coast_elapsed_ms = self.coast_elapsed_ms.saturating_add(dt_ms);
            let dt_sec = (dt_ms as f64) / 1000.0;
            self.coast_x += self.coast_vx * (dt_ms as f64 / 8.0);
            self.coast_vx *= (-dt_sec * 18.0).exp();
            let (cx, cy) = clamp_window_across_monitors(
                self.coast_x.round() as i32,
                self.coast_y.round() as i32,
                self.win_size.0,
                self.win_size.1,
                areas,
            );
            self.last_win_pos = (cx, cy);
            if self.coast_elapsed_ms >= LAND_COAST_MAX_MS || self.coast_vx.abs() < 0.35 {
                self.cancel();
                return NativeDragStep::FinishedMoved(cx, cy);
            }
            return NativeDragStep::MoveTo(cx, cy);
        }

        if left_button_down {
            self.saw_button_down = true;
        }

        let step_dx = f64::from(cursor.0.saturating_sub(self.last_cursor.0));
        let step_dy = f64::from(cursor.1.saturating_sub(self.last_cursor.1));
        if cursor != self.last_cursor {
            self.last_cursor = cursor;
            self.last_motion_ms = now_ms;
        }

        let frame_scale = 16.0 / (dt_ms as f64);
        let inst_vx = (step_dx * frame_scale).clamp(-45.0, 45.0);
        let inst_vy = (step_dy * frame_scale).clamp(-45.0, 45.0);
        self.smooth_vx = self.smooth_vx * 0.65 + inst_vx * 0.35;
        self.smooth_vy = self.smooth_vy * 0.65 + inst_vy * 0.35;

        if self.saw_button_down && !left_button_down {
            let was_dragging = matches!(self.phase, NativeDragPhase::Dragging);
            return self.finish_or_coast(was_dragging, now_ms);
        }

        if !self.saw_button_down && !left_button_down {
            let idle_ms = now_ms.saturating_sub(self.last_motion_ms);
            let timeout = if matches!(self.phase, NativeDragPhase::Dragging) {
                UIPI_DRAGGING_IDLE_TIMEOUT_MS
            } else {
                UIPI_ARMED_IDLE_TIMEOUT_MS
            };
            if idle_ms >= timeout {
                let was_dragging = matches!(self.phase, NativeDragPhase::Dragging);
                return self.finish_or_coast(was_dragging, now_ms);
            }
        }

        let dx = i64::from(cursor.0) - i64::from(self.mouse_start.0);
        let dy = i64::from(cursor.1) - i64::from(self.mouse_start.1);

        if matches!(self.phase, NativeDragPhase::Armed) {
            let dist_sq = dx.saturating_mul(dx).saturating_add(dy.saturating_mul(dy));
            let threshold_sq = i64::from(NATIVE_DRAG_THRESHOLD_PX)
                .saturating_mul(i64::from(NATIVE_DRAG_THRESHOLD_PX));
            if dist_sq < threshold_sq {
                return NativeDragStep::Idle;
            }
            self.phase = NativeDragPhase::Dragging;
        }

        if self.smooth_vx.abs() >= SHAKE_FLIP_MIN_SPEED {
            let dir: i8 = if self.smooth_vx > 0.0 { 1 } else { -1 };
            if now_ms.saturating_sub(self.shake_window_start_ms) > SHAKE_FLIP_WINDOW_MS {
                self.shake_window_start_ms = now_ms;
                self.shake_flips = 0;
            }
            if self.shake_last_dir != 0 && dir != self.shake_last_dir {
                self.shake_flips = self.shake_flips.saturating_add(1);
                if self.shake_flips >= SHAKE_FLIP_TRIGGER_COUNT {
                    self.shake_dizzy_pending = true;
                    self.shake_flips = 0;
                    self.shake_window_start_ms = now_ms;
                }
            }
            self.shake_last_dir = dir;
        }

        let raw_x = (i64::from(self.win_start.0) + dx)
            .clamp(i64::from(i32::MIN), i64::from(i32::MAX)) as i32;
        let raw_y = (i64::from(self.win_start.1) + dy)
            .clamp(i64::from(i32::MIN), i64::from(i32::MAX)) as i32;
        let (mut clamped_x, clamped_y) = clamp_window_across_monitors(
            raw_x,
            raw_y,
            self.win_size.0,
            self.win_size.1,
            areas,
        );

        if let Some(area) =
            select_best_work_area(clamped_x, clamped_y, self.win_size.0, self.win_size.1, areas)
        {
            let right_edge_x = area.right.saturating_sub(self.win_size.0).max(area.left);
            let dist_left = raw_x.saturating_sub(area.left);
            let dist_right = right_edge_x.saturating_sub(raw_x);
            let outer_left = !has_adjacent_monitor_on_side(
                area,
                "left",
                clamped_y,
                self.win_size.1,
                areas,
            );
            let outer_right = !has_adjacent_monitor_on_side(
                area,
                "right",
                clamped_y,
                self.win_size.1,
                areas,
            );

            if self.broke_out_side == Some("left") && dist_left > MAGNET_REARM_CLEAR_PX {
                self.broke_out_side = None;
            }
            if self.broke_out_side == Some("right") && dist_right > MAGNET_REARM_CLEAR_PX {
                self.broke_out_side = None;
            }

            match self.magnet_side {
                Some("left") => {
                    if !outer_left || dist_left > MAGNET_BREAK_OUT_PX {
                        self.magnet_side = None;
                        self.broke_out_side = Some("left");
                    } else {
                        clamped_x = area.left;
                    }
                }
                Some("right") => {
                    if !outer_right || dist_right > MAGNET_BREAK_OUT_PX {
                        self.magnet_side = None;
                        self.broke_out_side = Some("right");
                    } else {
                        clamped_x = right_edge_x;
                    }
                }
                _ => {
                    if outer_left
                        && self.broke_out_side != Some("left")
                        && dist_left <= MAGNET_SNAP_IN_PX
                    {
                        self.magnet_side = Some("left");
                        clamped_x = area.left;
                    } else if outer_right
                        && self.broke_out_side != Some("right")
                        && dist_right <= MAGNET_SNAP_IN_PX
                    {
                        self.magnet_side = Some("right");
                        clamped_x = right_edge_x;
                    }
                }
            }
        } else {
            self.magnet_side = None;
        }

        if (clamped_x, clamped_y) != self.last_win_pos {
            self.last_win_pos = (clamped_x, clamped_y);
            NativeDragStep::MoveTo(clamped_x, clamped_y)
        } else {
            NativeDragStep::Idle
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::window_win::geometry::RectI32;

    #[test]
    fn native_drag_upgrades_at_5px_clamps_work_area_and_finishes_on_button_up() {
        let work = [RectI32::new(0, 0, 1920, 1040)];
        let mut ctrl = NativeDragController::default();

        ctrl.arm((500, 300), (PET_WINDOW_WIDTH, PET_WINDOW_HEIGHT), (600, 400), true, 100);
        assert!(ctrl.is_active());
        assert!(!ctrl.is_dragging());

        assert_eq!(ctrl.poll((603, 402), true, &work, 108), NativeDragStep::Idle);
        assert!(!ctrl.is_dragging());

        assert_eq!(
            ctrl.poll((606, 400), true, &work, 116),
            NativeDragStep::MoveTo(506, 300)
        );
        assert!(ctrl.is_dragging());

        assert_eq!(
            ctrl.poll((2600, 1400), true, &work, 124),
            NativeDragStep::MoveTo(1920 - PET_WINDOW_WIDTH, 1040 - PET_WINDOW_HEIGHT)
        );

        assert_eq!(
            ctrl.poll((2600, 1400), false, &work, 132),
            NativeDragStep::FinishedMoved(1920 - PET_WINDOW_WIDTH, 1040 - PET_WINDOW_HEIGHT)
        );
        assert!(!ctrl.is_active());
    }

    #[test]
    fn native_drag_click_without_move_cancels_cleanly_and_uipi_fallback_does_not_abort_immediately() {
        let work = [RectI32::new(0, 0, 1920, 1040)];
        let mut ctrl = NativeDragController::default();

        ctrl.arm((400, 200), (PET_WINDOW_WIDTH, PET_WINDOW_HEIGHT), (450, 250), true, 100);
        assert_eq!(
            ctrl.poll((451, 251), false, &work, 150),
            NativeDragStep::CancelledUnmoved
        );
        assert!(!ctrl.is_active());

        ctrl.arm((400, 200), (PET_WINDOW_WIDTH, PET_WINDOW_HEIGHT), (450, 250), false, 1000);
        assert_eq!(ctrl.poll((452, 250), false, &work, 1016), NativeDragStep::Idle);
        assert!(ctrl.is_active(), "must not abort on first tick under UIPI");

        assert_eq!(
            ctrl.poll((480, 270), false, &work, 1032),
            NativeDragStep::MoveTo(430, 220)
        );
        assert_eq!(
            ctrl.poll((480, 270), false, &work, 2300),
            NativeDragStep::FinishedMoved(430, 220)
        );
        assert!(!ctrl.is_active());
    }

    #[test]
    fn native_drag_live_magnet_hysteresis_and_shake_dizzy_trigger() {
        let work = [RectI32::new(0, 0, 1920, 1040)];
        let mut ctrl = NativeDragController::default();

        ctrl.arm((200, 300), (PET_WINDOW_WIDTH, PET_WINDOW_HEIGHT), (300, 400), true, 100);
        assert_eq!(
            ctrl.poll((118, 400), true, &work, 116),
            NativeDragStep::MoveTo(0, 300)
        );
        assert_eq!(ctrl.magnet_side(), Some("left"));

        assert_eq!(ctrl.poll((128, 400), true, &work, 132), NativeDragStep::Idle);
        assert_eq!(ctrl.magnet_side(), Some("left"));

        assert_eq!(
            ctrl.poll((140, 400), true, &work, 148),
            NativeDragStep::MoveTo(40, 300)
        );
        assert_eq!(ctrl.magnet_side(), None);

        let mut t = 200u64;
        let mut triggered = false;
        let mut cx = 500;
        for step in 0..10 {
            cx += if step % 2 == 0 { 80 } else { -80 };
            t += 32;
            let _ = ctrl.poll((cx, 400), true, &work, t);
            if ctrl.take_shake_dizzy() {
                triggered = true;
                break;
            }
        }
        assert!(triggered, "rapid horizontal shaking should trigger dizzy event");
    }
}
