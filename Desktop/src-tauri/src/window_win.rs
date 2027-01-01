use serde::{Deserialize, Serialize};

pub const PET_WINDOW_WIDTH: i32 = 340;
pub const PET_WINDOW_HEIGHT: i32 = 380;
pub const POPOVER_WINDOW_WIDTH: i32 = 340;
pub const POPOVER_WINDOW_HEIGHT: i32 = 430;
pub const PANEL_WINDOW_WIDTH: i32 = 920;
pub const PANEL_WINDOW_HEIGHT: i32 = 640;

const EDGE_UNDOCK_NUDGE: i32 = 24;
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

    valid_areas
        .into_iter()
        .min_by_key(|area| {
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
        let y = pet_rect
            .bottom
            .saturating_sub(popover_h);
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
    // Generous inner band covering the sprite stage, quick trigger, and glint badge while
    // skipping the outermost 4% edge margin.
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

    /// Evaluates whether the host should clear `WS_EX_TRANSPARENT` so WebView2 receives
    /// `pointermove` again and re-samples `hitCanvas` alpha.
    /// Does NOT clear `click_through_enabled`; call `mark_recovered()` only after Win32 update succeeds.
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

    /// Commits recovery state only after the Win32 / WebView2 click-through disable succeeded.
    pub fn mark_recovered(&mut self) {
        self.click_through_enabled = false;
        self.last_pass_through_cursor = None;
    }
}

/// Pure transactional helper that updates extended window style and rolls back to `current`
/// if `notify_frame_changed` (`SetWindowPos`) fails, keeping OS and WebView state consistent.
pub fn apply_exstyle_with_rollback<FSet, FPos>(
    current: isize,
    next: isize,
    mut set_style: FSet,
    mut notify_frame_changed: FPos,
) -> Result<(), String>
where
    FSet: FnMut(isize) -> Result<(), String>,
    FPos: FnMut() -> Result<(), String>,
{
    if next == current {
        return Ok(());
    }
    set_style(next)?;
    if let Err(err) = notify_frame_changed() {
        let _ = set_style(current);
        let _ = notify_frame_changed();
        return Err(err);
    }
    Ok(())
}

/// Applies Win32 `WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW` plus `WS_EX_LAYERED | WS_EX_TRANSPARENT`
/// when `click_through` is enabled, strictly verifying all Win32 error codes and rolling back
/// `GWL_EXSTYLE` if `SetWindowPos` fails.
#[cfg(windows)]
pub fn apply_pet_win32_styles(hwnd_raw: isize, click_through: bool) -> Result<(), String> {
    use windows_sys::Win32::Foundation::{GetLastError, SetLastError, HWND};
    use windows_sys::Win32::UI::WindowsAndMessaging::{
        GetWindowLongPtrW, SetWindowLongPtrW, SetWindowPos, GWL_EXSTYLE, SWP_FRAMECHANGED,
        SWP_NOACTIVATE, SWP_NOMOVE, SWP_NOSIZE, SWP_NOZORDER, WS_EX_LAYERED, WS_EX_NOACTIVATE,
        WS_EX_TOOLWINDOW, WS_EX_TRANSPARENT,
    };

    if hwnd_raw == 0 {
        return Err("invalid null HWND".to_string());
    }
    let hwnd = hwnd_raw as HWND;
    let current = unsafe {
        SetLastError(0);
        let value = GetWindowLongPtrW(hwnd, GWL_EXSTYLE);
        if value == 0 && GetLastError() != 0 {
            return Err("Win32 GetWindowLongPtrW failed".to_string());
        }
        value
    };

    let mut next = current | (WS_EX_NOACTIVATE as isize) | (WS_EX_TOOLWINDOW as isize);
    if click_through {
        next |= (WS_EX_LAYERED as isize) | (WS_EX_TRANSPARENT as isize);
    } else {
        next &= !(WS_EX_TRANSPARENT as isize);
    }

    apply_exstyle_with_rollback(
        current,
        next,
        |style| unsafe {
            SetLastError(0);
            let prev = SetWindowLongPtrW(hwnd, GWL_EXSTYLE, style);
            if prev == 0 && GetLastError() != 0 {
                Err("Win32 SetWindowLongPtrW failed".to_string())
            } else {
                Ok(())
            }
        },
        || unsafe {
            let pos_ok = SetWindowPos(
                hwnd,
                std::ptr::null_mut(),
                0,
                0,
                0,
                0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED,
            );
            if pos_ok == 0 {
                Err("Win32 SetWindowPos failed".to_string())
            } else {
                Ok(())
            }
        },
    )
}

#[cfg(not(windows))]
pub fn apply_pet_win32_styles(_hwnd_raw: isize, _click_through: bool) -> Result<(), String> {
    Ok(())
}

/// Enumerates all connected display monitors' `WorkArea` rectangles (excluding OS taskbars).
#[cfg(windows)]
pub fn enumerate_monitor_work_areas() -> Vec<WorkArea> {
    use windows_sys::Win32::Foundation::{BOOL, LPARAM, RECT};
    use windows_sys::Win32::Graphics::Gdi::{
        EnumDisplayMonitors, GetMonitorInfoW, HDC, HMONITOR, MONITORINFO,
    };

    unsafe extern "system" fn enum_proc(
        hmonitor: HMONITOR,
        _hdc: HDC,
        _lprc: *mut RECT,
        dw_data: LPARAM,
    ) -> BOOL {
        if dw_data == 0 {
            return 1;
        }
        let areas = &mut *(dw_data as *mut Vec<WorkArea>);
        let mut info: MONITORINFO = std::mem::zeroed();
        info.cbSize = std::mem::size_of::<MONITORINFO>() as u32;
        if GetMonitorInfoW(hmonitor, &mut info) != 0 {
            let rc = info.rcWork;
            let area = RectI32::new(rc.left, rc.top, rc.right, rc.bottom);
            if area.is_valid() {
                areas.push(area);
            }
        }
        1
    }

    let mut areas: Vec<WorkArea> = Vec::new();
    unsafe {
        EnumDisplayMonitors(
            std::ptr::null_mut(),
            std::ptr::null(),
            Some(enum_proc),
            (&mut areas as *mut Vec<WorkArea>) as LPARAM,
        );
    }
    areas
}

#[cfg(not(windows))]
pub fn enumerate_monitor_work_areas() -> Vec<WorkArea> {
    vec![RectI32::new(0, 0, 1920, 1040)]
}

#[cfg(windows)]
pub fn get_cursor_pos() -> Option<(i32, i32)> {
    use windows_sys::Win32::Foundation::POINT;
    use windows_sys::Win32::UI::WindowsAndMessaging::GetCursorPos;

    let mut pt = POINT { x: 0, y: 0 };
    unsafe {
        if GetCursorPos(&mut pt) != 0 {
            Some((pt.x, pt.y))
        } else {
            None
        }
    }
}

#[cfg(not(windows))]
pub fn get_cursor_pos() -> Option<(i32, i32)> {
    None
}

#[cfg(windows)]
pub fn get_window_rect(hwnd_raw: isize) -> Option<RectI32> {
    use windows_sys::Win32::Foundation::{HWND, RECT};
    use windows_sys::Win32::UI::WindowsAndMessaging::GetWindowRect;

    if hwnd_raw == 0 {
        return None;
    }
    let mut rc = RECT {
        left: 0,
        top: 0,
        right: 0,
        bottom: 0,
    };
    unsafe {
        if GetWindowRect(hwnd_raw as HWND, &mut rc) != 0 {
            Some(RectI32::new(rc.left, rc.top, rc.right, rc.bottom))
        } else {
            None
        }
    }
}

#[cfg(not(windows))]
pub fn get_window_rect(_hwnd_raw: isize) -> Option<RectI32> {
    None
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn clamp_to_primary_work_area_excludes_taskbar() {
        let primary = RectI32::new(0, 0, 1920, 1040); // 40px taskbar at bottom
        // Bottom-right overshoot
        let (x, y) =
            clamp_window_to_work_area(1850, 900, PET_WINDOW_WIDTH, PET_WINDOW_HEIGHT, primary);
        assert_eq!(x, 1920 - PET_WINDOW_WIDTH);
        assert_eq!(y, 1040 - PET_WINDOW_HEIGHT);

        // Top-left undershoot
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

        // Inside negative-coord monitor but clipped below taskbar
        let (x, y) = clamp_window_across_monitors(
            -500,
            900,
            PET_WINDOW_WIDTH,
            PET_WINDOW_HEIGHT,
            &monitors,
        );
        assert_eq!(x, -500);
        assert_eq!(y, 1040 - PET_WINDOW_HEIGHT);

        // Far offscreen left (disconnected monitor scenario) snaps back into left_monitor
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
        let work = RectI32::new(0, 40, 1920, 1080); // Top taskbar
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

        // Pet near right edge -> popover opens to left of pet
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

        // Pet at left edge -> popover flips to right of pet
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

        // Anchor near bottom-left still clamps inside work area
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

        // Frontend sets click-through at transparent corner (1040, 440)
        recovery.set_click_through(true, Some((1040, 440)));

        // Stationary cursor does NOT flicker/recover
        assert!(!recovery.needs_recovery_for_cursor((1041, 441), pet_rect));
        assert!(recovery.click_through_enabled);

        // Moving cursor onto pet center (>= 6px) signals recovery, while keeping
        // `click_through_enabled == true` until Win32 update succeeds and `mark_recovered()` runs.
        assert!(recovery.needs_recovery_for_cursor((1170, 590), pet_rect));
        assert!(
            recovery.click_through_enabled,
            "state must remain enabled if Win32 recovery call fails"
        );
        // Subsequent poll still retries until marked recovered
        assert!(recovery.needs_recovery_for_cursor((1170, 590), pet_rect));
        recovery.mark_recovered();
        assert!(!recovery.click_through_enabled);

        // Cursor leaving pet rect and later re-entering from outside recovers cleanly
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
            (510, 570)
        );
        assert_eq!(
            logical_size_to_physical(PET_WINDOW_WIDTH, PET_WINDOW_HEIGHT, 2.0),
            (680, 760)
        );
        // Non-finite or zero scale safely falls back to 1.0
        assert_eq!(logical_point_to_physical(120, 80, f64::NAN), (120, 80));
        assert_eq!(logical_point_to_physical(120, 80, 0.0), (120, 80));
    }

    #[test]
    fn apply_exstyle_with_rollback_restores_current_when_frame_notify_fails() {
        use std::cell::RefCell;

        let style = RefCell::new(0x0008_0080isize);
        let log = RefCell::new(Vec::<String>::new());

        let result = apply_exstyle_with_rollback(
            0x0008_0080,
            0x0008_00A0,
            |next_style| {
                log.borrow_mut().push(format!("set:{next_style:#x}"));
                *style.borrow_mut() = next_style;
                Ok(())
            },
            || {
                let first_call = !log.borrow().iter().any(|s| s == "pos:fail");
                if first_call {
                    log.borrow_mut().push("pos:fail".to_string());
                    Err("Win32 SetWindowPos failed".to_string())
                } else {
                    log.borrow_mut().push("pos:rollback".to_string());
                    Ok(())
                }
            },
        );

        assert!(result.is_err());
        assert_eq!(*style.borrow(), 0x0008_0080, "style must be rolled back");
        assert_eq!(
            *log.borrow(),
            vec!["set:0x800a0", "pos:fail", "set:0x80080", "pos:rollback"]
        );
    }
}
