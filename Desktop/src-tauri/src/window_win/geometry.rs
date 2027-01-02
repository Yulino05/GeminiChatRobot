use serde::{Deserialize, Serialize};

pub const PET_WINDOW_WIDTH: i32 = 432;
pub const PET_WINDOW_HEIGHT: i32 = 344;
pub const POPOVER_WINDOW_WIDTH: i32 = 340;
pub const POPOVER_WINDOW_HEIGHT: i32 = 430;
pub const PANEL_WINDOW_WIDTH: i32 = 444;
pub const PANEL_WINDOW_HEIGHT: i32 = 428;

const EDGE_UNDOCK_NUDGE: i32 = 24;
pub const EDGE_SNAP_THRESHOLD_PX: i32 = 28;
const POPOVER_GAP: i32 = 12;
const REENTRY_MOVE_THRESHOLD_PX: i32 = 6;

/// Inclusive-exclusive 2D integer rectangle in screen coordinates (physical or logical).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct RectI32 {
    pub left: i32,
    pub top: i32,
    pub right: i32,
    pub bottom: i32,
}

impl RectI32 {
    pub const fn new(left: i32, top: i32, right: i32, bottom: i32) -> Self {
        Self {
            left,
            top,
            right,
            bottom,
        }
    }

    pub const fn from_pos_size(x: i32, y: i32, width: i32, height: i32) -> Self {
        Self {
            left: x,
            top: y,
            right: x.saturating_add(width),
            bottom: y.saturating_add(height),
        }
    }

    pub const fn width(&self) -> i32 {
        self.right.saturating_sub(self.left)
    }

    pub const fn height(&self) -> i32 {
        self.bottom.saturating_sub(self.top)
    }

    pub const fn is_valid(&self) -> bool {
        self.right > self.left && self.bottom > self.top
    }

    pub const fn contains_point(&self, x: i32, y: i32) -> bool {
        x >= self.left && x < self.right && y >= self.top && y < self.bottom
    }
}

pub type WorkArea = RectI32;

/// Clamps a window origin `(x, y)` with size `(width, height)` strictly inside `work_area`
/// (which excludes OS taskbars). Works cleanly with negative multi-monitor coordinates.
pub fn clamp_window_to_work_area(
    x: i32,
    y: i32,
    width: i32,
    height: i32,
    work_area: WorkArea,
) -> (i32, i32) {
    if !work_area.is_valid() {
        return (x, y);
    }
    let safe_w = width.max(0);
    let safe_h = height.max(0);

    let max_x = work_area.right.saturating_sub(safe_w);
    let max_y = work_area.bottom.saturating_sub(safe_h);

    let clamped_x = if max_x < work_area.left {
        work_area.left
    } else {
        x.clamp(work_area.left, max_x)
    };
    let clamped_y = if max_y < work_area.top {
        work_area.top
    } else {
        y.clamp(work_area.top, max_y)
    };

    (clamped_x, clamped_y)
}

/// Selects the best monitor `WorkArea` for a window rect:
/// 1. The work area containing the window center if any;
/// 2. Otherwise, the work area whose clamped point is closest to the window center.
pub fn select_best_work_area(
    x: i32,
    y: i32,
    width: i32,
    height: i32,
    areas: &[WorkArea],
) -> Option<WorkArea> {
    let valid_areas: Vec<WorkArea> = areas.iter().copied().filter(|a| a.is_valid()).collect();
    if valid_areas.is_empty() {
        return None;
    }

    let center_x = i64::from(x) + i64::from(width.max(0)) / 2;
    let center_y = i64::from(y) + i64::from(height.max(0)) / 2;

    for area in &valid_areas {
        if center_x >= i64::from(area.left)
            && center_x < i64::from(area.right)
            && center_y >= i64::from(area.top)
            && center_y < i64::from(area.bottom)
        {
            return Some(*area);
        }
    }

    valid_areas.into_iter().min_by_key(|area| {
        let nearest_x = center_x.clamp(i64::from(area.left), i64::from(area.right));
        let nearest_y = center_y.clamp(i64::from(area.top), i64::from(area.bottom));
        let dx = center_x - nearest_x;
        let dy = center_y - nearest_y;
        dx.saturating_mul(dx).saturating_add(dy.saturating_mul(dy))
    })
}

/// Clamps `(x, y)` to the closest valid monitor `WorkArea`.
pub fn clamp_window_across_monitors(
    x: i32,
    y: i32,
    width: i32,
    height: i32,
    areas: &[WorkArea],
) -> (i32, i32) {
    match select_best_work_area(x, y, width, height, areas) {
        Some(area) => clamp_window_to_work_area(x, y, width, height, area),
        None => (x, y),
    }
}

/// Computes the clamped position when toggling edge dock on `side` (`"left"` or `"right"`).
/// Keeps the full pet window strictly inside `work_area` while the frontend renders the peek offset.
pub fn compute_edge_dock_position(
    current_x: i32,
    current_y: i32,
    width: i32,
    height: i32,
    docked: bool,
    side: &str,
    work_area: WorkArea,
) -> (i32, i32) {
    let target_x = if docked {
        if side == "left" {
            work_area.left
        } else {
            work_area.right.saturating_sub(width)
        }
    } else if side == "left" && current_x <= work_area.left + EDGE_UNDOCK_NUDGE {
        work_area.left.saturating_add(EDGE_UNDOCK_NUDGE)
    } else if side != "left"
        && current_x >= work_area.right.saturating_sub(width).saturating_sub(EDGE_UNDOCK_NUDGE)
    {
        work_area
            .right
            .saturating_sub(width)
            .saturating_sub(EDGE_UNDOCK_NUDGE)
    } else {
        current_x
    };

    clamp_window_to_work_area(target_x, current_y, width, height, work_area)
}

/// Checks whether another monitor `WorkArea` borders `area` on the given horizontal `side`
/// (`"left"` or `"right"`) overlapping vertically with `[win_y, win_y + height)`.
pub(super) fn has_adjacent_monitor_on_side(
    area: WorkArea,
    side: &str,
    win_y: i32,
    height: i32,
    areas: &[WorkArea],
) -> bool {
    let win_bottom = win_y.saturating_add(height.max(1));
    let tol = 32;
    for other in areas {
        if !other.is_valid() || *other == area {
            continue;
        }
        let vertical_overlap = other.top < win_bottom && other.bottom > win_y;
        if !vertical_overlap {
            continue;
        }
        if side == "left" && (other.right - area.left).abs() <= tol {
            return true;
        }
        if side == "right" && (other.left - area.right).abs() <= tol {
            return true;
        }
    }
    false
}

/// Detects whether a finished drag near the outer left/right edge of its monitor should
/// magnetically snap into edge-dock mode. Never snaps across shared multi-monitor seams.
pub fn detect_edge_dock_snap(
    x: i32,
    y: i32,
    width: i32,
    height: i32,
    areas: &[WorkArea],
    threshold_px: i32,
) -> Option<(String, i32, i32)> {
    let area = select_best_work_area(x, y, width, height, areas)?;
    let safe_w = width.max(0);
    let safe_h = height.max(0);
    let thresh = threshold_px.max(0);
    let (_, clamped_y) = clamp_window_to_work_area(x, y, safe_w, safe_h, area);

    let near_left = x <= area.left.saturating_add(thresh);
    let near_right = x.saturating_add(safe_w) >= area.right.saturating_sub(thresh);

    if near_left && !has_adjacent_monitor_on_side(area, "left", clamped_y, safe_h, areas) {
        return Some(("left".to_string(), area.left, clamped_y));
    }
    if near_right && !has_adjacent_monitor_on_side(area, "right", clamped_y, safe_h, areas) {
        let right_x = area.right.saturating_sub(safe_w).max(area.left);
        return Some(("right".to_string(), right_x, clamped_y));
    }
    None
}

/// Computes a safe `WorkArea`-clamped position for the independent `popover` window adjacent to `pet`
/// (or anchored near an explicit screen point `(anchor_x, anchor_y)`).
pub fn compute_popover_position(
    pet_rect: RectI32,
    popover_w: i32,
    popover_h: i32,
    anchor: Option<(i32, i32)>,
    work_area: WorkArea,
) -> (i32, i32) {
    let (raw_x, raw_y) = if let Some((ax, ay)) = anchor {
        let left_candidate = ax.saturating_sub(popover_w).saturating_sub(POPOVER_GAP);
        let x = if left_candidate >= work_area.left {
            left_candidate
        } else {
            ax.saturating_add(POPOVER_GAP)
        };
        let y = ay.saturating_sub(popover_h / 4);
        (x, y)
    } else {
        let left_of_pet = pet_rect
            .left
            .saturating_sub(popover_w)
            .saturating_sub(POPOVER_GAP);
        let right_of_pet = pet_rect.right.saturating_add(POPOVER_GAP);
        let x = if left_of_pet >= work_area.left {
            left_of_pet
        } else if right_of_pet.saturating_add(popover_w) <= work_area.right {
            right_of_pet
        } else {
            left_of_pet
        };
        let y = pet_rect.bottom.saturating_sub(popover_h);
        (x, y)
    };

    clamp_window_to_work_area(raw_x, raw_y, popover_w, popover_h, work_area)
}

/// Checks whether a cursor point lies inside the interactive pet band (central stage & overlays).
pub fn is_point_in_pet_interactive_band(cursor_x: i32, cursor_y: i32, pet_rect: RectI32) -> bool {
    if !pet_rect.is_valid() || !pet_rect.contains_point(cursor_x, cursor_y) {
        return false;
    }
    let w = pet_rect.width();
    let h = pet_rect.height();
    let margin_x = (w / 25).max(4);
    let margin_y = (h / 25).max(4);
    let inner = RectI32::new(
        pet_rect.left + margin_x,
        pet_rect.top + margin_y,
        pet_rect.right - margin_x,
        pet_rect.bottom - margin_y,
    );
    if !inner.is_valid() {
        return true;
    }
    inner.contains_point(cursor_x, cursor_y)
}

/// Converts CSS logical screen coordinates into physical pixels using monitor DPI `scale_factor`.
pub fn logical_point_to_physical(x: i32, y: i32, scale_factor: f64) -> (i32, i32) {
    let scale = if scale_factor.is_finite() && scale_factor > 0.0 {
        scale_factor
    } else {
        1.0
    };
    let px = (f64::from(x) * scale)
        .round()
        .clamp(f64::from(i32::MIN), f64::from(i32::MAX)) as i32;
    let py = (f64::from(y) * scale)
        .round()
        .clamp(f64::from(i32::MIN), f64::from(i32::MAX)) as i32;
    (px, py)
}

/// Converts logical window dimensions into physical pixels using monitor DPI `scale_factor`.
pub fn logical_size_to_physical(w: i32, h: i32, scale_factor: f64) -> (i32, i32) {
    let scale = if scale_factor.is_finite() && scale_factor > 0.0 {
        scale_factor
    } else {
        1.0
    };
    let pw = (f64::from(w.max(0)) * scale)
        .round()
        .clamp(0.0, f64::from(i32::MAX)) as i32;
    let ph = (f64::from(h.max(0)) * scale)
        .round()
        .clamp(0.0, f64::from(i32::MAX)) as i32;
    (pw, ph)
}

/// Tracks click-through recovery so a `WS_EX_TRANSPARENT` pet window never gets permanently stuck
/// unclickable when the user moves the cursor from a transparent margin onto the character body.
#[derive(Debug, Clone, Default)]
pub struct ClickThroughRecoveryState {
    pub click_through_enabled: bool,
    last_pass_through_cursor: Option<(i32, i32)>,
}

impl ClickThroughRecoveryState {
    pub fn set_click_through(&mut self, enabled: bool, cursor: Option<(i32, i32)>) {
        self.click_through_enabled = enabled;
        self.last_pass_through_cursor = if enabled { cursor } else { None };
    }

    pub fn needs_recovery_for_cursor(&mut self, cursor: (i32, i32), pet_rect: RectI32) -> bool {
        if !self.click_through_enabled {
            return false;
        }
        if !is_point_in_pet_interactive_band(cursor.0, cursor.1, pet_rect) {
            self.last_pass_through_cursor = None;
            return false;
        }
        match self.last_pass_through_cursor {
            None => true,
            Some((px, py)) => {
                let dist = (i64::from(cursor.0) - i64::from(px))
                    .abs()
                    .saturating_add((i64::from(cursor.1) - i64::from(py)).abs());
                dist >= i64::from(REENTRY_MOVE_THRESHOLD_PX)
            }
        }
    }

    pub fn mark_recovered(&mut self) {
        self.click_through_enabled = false;
        self.last_pass_through_cursor = None;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn clamp_to_primary_work_area_excludes_taskbar() {
        let primary = RectI32::new(0, 0, 1920, 1040);
        let (x, y) =
            clamp_window_to_work_area(1850, 900, PET_WINDOW_WIDTH, PET_WINDOW_HEIGHT, primary);
        assert_eq!(x, 1920 - PET_WINDOW_WIDTH);
        assert_eq!(y, 1040 - PET_WINDOW_HEIGHT);

        let (x2, y2) =
            clamp_window_to_work_area(-50, -30, PET_WINDOW_WIDTH, PET_WINDOW_HEIGHT, primary);
        assert_eq!(x2, 0);
        assert_eq!(y2, 0);
    }

    #[test]
    fn clamp_across_negative_coord_secondary_monitor() {
        let left_monitor = RectI32::new(-1920, 0, 0, 1040);
        let primary = RectI32::new(0, 0, 1920, 1040);
        let monitors = [left_monitor, primary];

        let (x, y) = clamp_window_across_monitors(
            -500,
            900,
            PET_WINDOW_WIDTH,
            PET_WINDOW_HEIGHT,
            &monitors,
        );
        assert_eq!(x, -500);
        assert_eq!(y, 1040 - PET_WINDOW_HEIGHT);

        let (x2, y2) = clamp_window_across_monitors(
            -4000,
            500,
            PET_WINDOW_WIDTH,
            PET_WINDOW_HEIGHT,
            &monitors,
        );
        assert_eq!(x2, -1920);
        assert_eq!(y2, 500);
    }

    #[test]
    fn oversized_window_pins_to_work_area_origin() {
        let tiny = RectI32::new(100, 50, 300, 250);
        let (x, y) = clamp_window_to_work_area(200, 200, 500, 600, tiny);
        assert_eq!((x, y), (100, 50));
    }

    #[test]
    fn edge_dock_and_undock_stay_inside_work_area() {
        let work = RectI32::new(0, 40, 1920, 1080);
        let (rx, ry) = compute_edge_dock_position(
            800,
            300,
            PET_WINDOW_WIDTH,
            PET_WINDOW_HEIGHT,
            true,
            "right",
            work,
        );
        assert_eq!(rx, 1920 - PET_WINDOW_WIDTH);
        assert_eq!(ry, 300);

        let (ux, uy) = compute_edge_dock_position(
            rx,
            ry,
            PET_WINDOW_WIDTH,
            PET_WINDOW_HEIGHT,
            false,
            "right",
            work,
        );
        assert_eq!(ux, 1920 - PET_WINDOW_WIDTH - EDGE_UNDOCK_NUDGE);
        assert_eq!(uy, 300);

        let (lx, ly) = compute_edge_dock_position(
            800,
            10,
            PET_WINDOW_WIDTH,
            PET_WINDOW_HEIGHT,
            true,
            "left",
            work,
        );
        assert_eq!(lx, 0);
        assert_eq!(ly, 40);
    }

    #[test]
    fn popover_positioning_flips_side_and_clamps_to_work_area() {
        let work = RectI32::new(0, 0, 1920, 1040);

        let pet_right = RectI32::from_pos_size(1580, 600, PET_WINDOW_WIDTH, PET_WINDOW_HEIGHT);
        let (px, py) = compute_popover_position(
            pet_right,
            POPOVER_WINDOW_WIDTH,
            POPOVER_WINDOW_HEIGHT,
            None,
            work,
        );
        assert_eq!(px, 1580 - POPOVER_WINDOW_WIDTH - POPOVER_GAP);
        assert!(py >= work.top && py + POPOVER_WINDOW_HEIGHT <= work.bottom);

        let pet_left = RectI32::from_pos_size(0, 200, PET_WINDOW_WIDTH, PET_WINDOW_HEIGHT);
        let (px2, py2) = compute_popover_position(
            pet_left,
            POPOVER_WINDOW_WIDTH,
            POPOVER_WINDOW_HEIGHT,
            None,
            work,
        );
        assert_eq!(px2, PET_WINDOW_WIDTH + POPOVER_GAP);
        assert!(py2 >= work.top && py2 + POPOVER_WINDOW_HEIGHT <= work.bottom);

        let (ax, ay) = compute_popover_position(
            pet_left,
            POPOVER_WINDOW_WIDTH,
            POPOVER_WINDOW_HEIGHT,
            Some((10, 1020)),
            work,
        );
        assert!(ax >= work.left && ax + POPOVER_WINDOW_WIDTH <= work.right);
        assert!(ay >= work.top && ay + POPOVER_WINDOW_HEIGHT <= work.bottom);
    }

    #[test]
    fn click_through_recovery_prevents_stuck_transparent_pet() {
        let pet_rect = RectI32::from_pos_size(1000, 400, PET_WINDOW_WIDTH, PET_WINDOW_HEIGHT);
        let mut recovery = ClickThroughRecoveryState::default();

        recovery.set_click_through(true, Some((1040, 440)));

        assert!(!recovery.needs_recovery_for_cursor((1041, 441), pet_rect));
        assert!(recovery.click_through_enabled);

        assert!(recovery.needs_recovery_for_cursor((1170, 590), pet_rect));
        assert!(
            recovery.click_through_enabled,
            "state must remain enabled if Win32 recovery call fails"
        );
        assert!(recovery.needs_recovery_for_cursor((1170, 590), pet_rect));
        recovery.mark_recovered();
        assert!(!recovery.click_through_enabled);

        recovery.set_click_through(true, Some((1040, 440)));
        assert!(!recovery.needs_recovery_for_cursor((200, 200), pet_rect));
        assert!(recovery.needs_recovery_for_cursor((1150, 550), pet_rect));
        assert!(recovery.click_through_enabled);
        recovery.mark_recovered();
        assert!(!recovery.click_through_enabled);
    }

    #[test]
    fn click_through_recovery_handles_extreme_i32_coordinates_without_overflow() {
        let pet_rect = RectI32::from_pos_size(1000, 400, PET_WINDOW_WIDTH, PET_WINDOW_HEIGHT);
        let mut recovery = ClickThroughRecoveryState::default();
        recovery.set_click_through(true, Some((i32::MIN, i32::MAX)));
        assert!(recovery.needs_recovery_for_cursor((1170, 590), pet_rect));
        assert!(recovery.click_through_enabled);

        recovery.set_click_through(true, Some((i32::MAX, i32::MIN)));
        assert!(recovery.needs_recovery_for_cursor((1170, 590), pet_rect));
    }

    #[test]
    fn logical_to_physical_conversion_scales_correctly_on_high_dpi() {
        assert_eq!(logical_point_to_physical(100, 200, 1.5), (150, 300));
        assert_eq!(logical_point_to_physical(-100, 50, 2.0), (-200, 100));
        assert_eq!(
            logical_size_to_physical(PET_WINDOW_WIDTH, PET_WINDOW_HEIGHT, 1.5),
            (648, 516)
        );
        assert_eq!(
            logical_size_to_physical(PET_WINDOW_WIDTH, PET_WINDOW_HEIGHT, 2.0),
            (864, 688)
        );
        assert_eq!(logical_point_to_physical(120, 80, f64::NAN), (120, 80));
        assert_eq!(logical_point_to_physical(120, 80, 0.0), (120, 80));
    }

    #[test]
    fn detect_edge_dock_snap_latches_outer_edges_and_skips_shared_monitor_seams() {
        let left_mon = RectI32::new(-1920, 0, 0, 1040);
        let right_mon = RectI32::new(0, 0, 1920, 1040);
        let dual = [left_mon, right_mon];

        let snap_left = detect_edge_dock_snap(
            -1910,
            300,
            PET_WINDOW_WIDTH,
            PET_WINDOW_HEIGHT,
            &dual,
            EDGE_SNAP_THRESHOLD_PX,
        );
        assert_eq!(snap_left, Some(("left".to_string(), -1920, 300)));

        let snap_right = detect_edge_dock_snap(
            1920 - PET_WINDOW_WIDTH - 12,
            300,
            PET_WINDOW_WIDTH,
            PET_WINDOW_HEIGHT,
            &dual,
            EDGE_SNAP_THRESHOLD_PX,
        );
        assert_eq!(
            snap_right,
            Some(("right".to_string(), 1920 - PET_WINDOW_WIDTH, 300))
        );

        let seam = detect_edge_dock_snap(
            8,
            300,
            PET_WINDOW_WIDTH,
            PET_WINDOW_HEIGHT,
            &dual,
            EDGE_SNAP_THRESHOLD_PX,
        );
        assert_eq!(seam, None);

        let center = detect_edge_dock_snap(
            800,
            300,
            PET_WINDOW_WIDTH,
            PET_WINDOW_HEIGHT,
            &dual,
            EDGE_SNAP_THRESHOLD_PX,
        );
        assert_eq!(center, None);
    }
}
