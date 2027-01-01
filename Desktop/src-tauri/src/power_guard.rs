use crate::window_win::RectI32;
use serde::{Deserialize, Serialize};
use std::collections::VecDeque;

const FULLSCREEN_TOLERANCE_PX: i32 = 2;
const WEBVIEW_RELOAD_COOLDOWN_SEC: u64 = 15;
const MAX_WEBVIEW_RELOADS_PER_SESSION: u32 = 5;
const DEFAULT_INPUT_RATE_WINDOW_MS: u64 = 60_000;
const MAX_INPUT_TIMESTAMPS: usize = 512;

/// Power & privacy guard state synced with the frontend (`desktop://power-state`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct PowerGuardState {
    pub fullscreen_active: bool,
    pub dnd_enabled: bool,
    pub stealth_active: bool,
    pub webview_reloaded: bool,
    pub idle_input_hook_enabled: bool,
}

impl Default for PowerGuardState {
    fn default() -> Self {
        Self {
            fullscreen_active: false,
            dnd_enabled: false,
            stealth_active: false,
            webview_reloaded: false,
            idle_input_hook_enabled: false,
        }
    }
}

/// Pure geometry classifier for foreground fullscreen detection.
/// Ignores desktop shell / taskbar / our own companion windows.
pub fn is_foreground_fullscreen(
    window_rect: RectI32,
    monitor_rect: RectI32,
    is_ignored_window: bool,
) -> bool {
    if is_ignored_window || !window_rect.is_valid() || !monitor_rect.is_valid() {
        return false;
    }
    window_rect.left <= monitor_rect.left + FULLSCREEN_TOLERANCE_PX
        && window_rect.top <= monitor_rect.top + FULLSCREEN_TOLERANCE_PX
        && window_rect.right >= monitor_rect.right - FULLSCREEN_TOLERANCE_PX
        && window_rect.bottom >= monitor_rect.bottom - FULLSCREEN_TOLERANCE_PX
}

/// Returns `true` if the Win32 window class name belongs to the Windows desktop shell or taskbar.
pub fn is_ignored_shell_class(class_name: &str) -> bool {
    matches!(
        class_name,
        "Progman" | "WorkerW" | "Shell_TrayWnd" | "Shell_SecondaryTrayWnd"
    )
}

/// Pure style classifier: returns `false` for standard maximized or framed desktop windows
/// (e.g. maximized Chrome/Electron/IDE windows when the taskbar auto-hides), and `true`
/// only for borderless / popup fullscreen surfaces such as games or F11 fullscreen video.
pub fn is_window_style_fullscreen_eligible(style: isize) -> bool {
    const WS_MAXIMIZE: isize = 0x0100_0000;
    const WS_CAPTION: isize = 0x00C0_0000;
    const WS_THICKFRAME: isize = 0x0004_0000;

    if (style & WS_MAXIMIZE) != 0 {
        return false;
    }
    if (style & WS_THICKFRAME) != 0 {
        return false;
    }
    if (style & WS_CAPTION) == WS_CAPTION {
        return false;
    }
    true
}

/// Probes Windows foreground window against its monitor bounds, ignoring shell, framed/maximized
/// desktop apps, and own HWNDs.
#[cfg(windows)]
pub fn detect_foreground_fullscreen(own_hwnds: &[isize]) -> bool {
    use windows_sys::Win32::Foundation::RECT;
    use windows_sys::Win32::Graphics::Gdi::{
        GetMonitorInfoW, MonitorFromWindow, MONITORINFO, MONITOR_DEFAULTTONEAREST,
    };
    use windows_sys::Win32::UI::WindowsAndMessaging::{
        GetClassNameW, GetForegroundWindow, GetWindowLongPtrW, GetWindowRect, IsIconic,
        IsWindowVisible, GWL_STYLE,
    };

    unsafe {
        let fg = GetForegroundWindow();
        if fg.is_null() {
            return false;
        }
        let fg_raw = fg as isize;
        if own_hwnds.contains(&fg_raw) {
            return false;
        }
        if IsWindowVisible(fg) == 0 || IsIconic(fg) != 0 {
            return false;
        }

        let style = GetWindowLongPtrW(fg, GWL_STYLE);
        if !is_window_style_fullscreen_eligible(style) {
            return false;
        }

        let mut class_buf = [0u16; 128];
        let len = GetClassNameW(fg, class_buf.as_mut_ptr(), class_buf.len() as i32);
        let class_name = if len > 0 {
            String::from_utf16_lossy(&class_buf[..len as usize])
        } else {
            String::new()
        };
        if is_ignored_shell_class(&class_name) {
            return false;
        }

        let mut win_rc = RECT {
            left: 0,
            top: 0,
            right: 0,
            bottom: 0,
        };
        if GetWindowRect(fg, &mut win_rc) == 0 {
            return false;
        }

        let hmon = MonitorFromWindow(fg, MONITOR_DEFAULTTONEAREST);
        if hmon.is_null() {
            return false;
        }
        let mut mon_info: MONITORINFO = std::mem::zeroed();
        mon_info.cbSize = std::mem::size_of::<MONITORINFO>() as u32;
        if GetMonitorInfoW(hmon, &mut mon_info) == 0 {
            return false;
        }

        let win_rect = RectI32::new(win_rc.left, win_rc.top, win_rc.right, win_rc.bottom);
        let mon_rect = RectI32::new(
            mon_info.rcMonitor.left,
            mon_info.rcMonitor.top,
            mon_info.rcMonitor.right,
            mon_info.rcMonitor.bottom,
        );
        is_foreground_fullscreen(win_rect, mon_rect, false)
    }
}

#[cfg(not(windows))]
pub fn detect_foreground_fullscreen(_own_hwnds: &[isize]) -> bool {
    false
}

/// Zero-content input-rate meter slot (disabled by default).
/// Records ONLY monotonic timestamps to compute an aggregate events-per-minute rate;
/// structurally incapable of storing any key code, character, or text content.
#[derive(Debug, Clone)]
pub struct ZeroContentInputRateMeter {
    enabled: bool,
    window_ms: u64,
    timestamps_ms: VecDeque<u64>,
}

impl Default for ZeroContentInputRateMeter {
    fn default() -> Self {
        Self::new(false, DEFAULT_INPUT_RATE_WINDOW_MS)
    }
}

impl ZeroContentInputRateMeter {
    pub fn new(enabled: bool, window_ms: u64) -> Self {
        Self {
            enabled,
            window_ms: window_ms.max(1_000),
            timestamps_ms: VecDeque::new(),
        }
    }

    pub fn is_enabled(&self) -> bool {
        self.enabled
    }

    pub fn set_enabled(&mut self, enabled: bool) {
        self.enabled = enabled;
        if !enabled {
            self.timestamps_ms.clear();
        }
    }

    /// Records an anonymous activity tick timestamp. No-op when disabled.
    pub fn record_activity_tick(&mut self, now_ms: u64) {
        if !self.enabled {
            return;
        }
        self.prune(now_ms);
        if self.timestamps_ms.len() >= MAX_INPUT_TIMESTAMPS {
            self.timestamps_ms.pop_front();
        }
        self.timestamps_ms.push_back(now_ms);
    }

    /// Computes anonymous events-per-minute within the sliding window.
    pub fn events_per_minute(&mut self, now_ms: u64) -> f64 {
        if !self.enabled {
            return 0.0;
        }
        self.prune(now_ms);
        let count = self.timestamps_ms.len() as f64;
        count * (60_000.0 / self.window_ms as f64)
    }

    pub fn sample_count(&self) -> usize {
        self.timestamps_ms.len()
    }

    fn prune(&mut self, now_ms: u64) {
        let cutoff = now_ms.saturating_sub(self.window_ms);
        while let Some(&front) = self.timestamps_ms.front() {
            if front < cutoff {
                self.timestamps_ms.pop_front();
            } else {
                break;
            }
        }
    }
}

/// Coordinates stealth mode, fullscreen detection state, WebView2 crash reload bounds,
/// and the optional zero-content input-rate meter.
#[derive(Debug, Clone, Default)]
pub struct PowerGuardController {
    state: PowerGuardState,
    webview_reload_count: u32,
    last_webview_reload_epoch: Option<u64>,
    input_meter: ZeroContentInputRateMeter,
}

impl PowerGuardController {
    pub fn new(dnd_enabled: bool) -> Self {
        Self {
            state: PowerGuardState {
                dnd_enabled,
                ..Default::default()
            },
            webview_reload_count: 0,
            last_webview_reload_epoch: None,
            input_meter: ZeroContentInputRateMeter::default(),
        }
    }

    pub fn state(&self) -> PowerGuardState {
        self.state.clone()
    }

    pub fn webview_reload_count(&self) -> u32 {
        self.webview_reload_count
    }

    pub fn toggle_stealth(&mut self) -> PowerGuardState {
        self.state.stealth_active = !self.state.stealth_active;
        self.state.clone()
    }

    pub fn set_stealth(&mut self, active: bool) -> Option<PowerGuardState> {
        if self.state.stealth_active == active {
            return None;
        }
        self.state.stealth_active = active;
        Some(self.state.clone())
    }

    pub fn set_fullscreen_active(&mut self, active: bool) -> Option<PowerGuardState> {
        if self.state.fullscreen_active == active {
            return None;
        }
        self.state.fullscreen_active = active;
        Some(self.state.clone())
    }

    pub fn set_dnd_enabled(&mut self, enabled: bool) -> Option<PowerGuardState> {
        if self.state.dnd_enabled == enabled {
            return None;
        }
        self.state.dnd_enabled = enabled;
        Some(self.state.clone())
    }

    pub fn set_idle_input_hook_enabled(&mut self, enabled: bool) -> Option<PowerGuardState> {
        if self.state.idle_input_hook_enabled == enabled {
            return None;
        }
        self.state.idle_input_hook_enabled = enabled;
        self.input_meter.set_enabled(enabled);
        Some(self.state.clone())
    }

    pub fn input_meter_mut(&mut self) -> &mut ZeroContentInputRateMeter {
        &mut self.input_meter
    }

    /// Attempts to schedule a bounded WebView2 recovery reload (cooldown + session cap).
    /// Returns `Some(updated_state)` if reload is permitted, `None` if rate-limited.
    pub fn try_record_webview_reload(&mut self, now_epoch_sec: u64) -> Option<PowerGuardState> {
        if self.webview_reload_count >= MAX_WEBVIEW_RELOADS_PER_SESSION {
            return None;
        }
        if let Some(last) = self.last_webview_reload_epoch {
            if now_epoch_sec.saturating_sub(last) < WEBVIEW_RELOAD_COOLDOWN_SEC {
                return None;
            }
        }
        self.webview_reload_count += 1;
        self.last_webview_reload_epoch = Some(now_epoch_sec);
        self.state.webview_reloaded = true;
        Some(self.state.clone())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn fullscreen_classifier_distinguishes_fullscreen_windowed_and_shell() {
        let monitor = RectI32::new(0, 0, 1920, 1080);

        // Exact borderless fullscreen game
        assert!(is_foreground_fullscreen(
            RectI32::new(0, 0, 1920, 1080),
            monitor,
            false
        ));
        // Slight multi-monitor border overhang
        assert!(is_foreground_fullscreen(
            RectI32::new(-2, -1, 1922, 1081),
            monitor,
            false
        ));
        // Maximized normal window stops above 40px taskbar -> NOT fullscreen
        assert!(!is_foreground_fullscreen(
            RectI32::new(0, 0, 1920, 1040),
            monitor,
            false
        ));
        // Desktop shell covering entire monitor -> ignored
        assert!(!is_foreground_fullscreen(monitor, monitor, true));
        assert!(is_ignored_shell_class("Progman"));
        assert!(is_ignored_shell_class("WorkerW"));
        assert!(is_ignored_shell_class("Shell_TrayWnd"));
        assert!(!is_ignored_shell_class("Chrome_WidgetWin_1"));

        // Maximized Electron/Chrome window (auto-hidden taskbar) must NEVER trigger fullscreen pause
        assert!(!is_window_style_fullscreen_eligible(0x15C7_0000));
        // Standard framed/resizable window must not trigger fullscreen pause
        assert!(!is_window_style_fullscreen_eligible(0x14CF_0000));
        // True borderless popup fullscreen game / F11 video surface IS eligible
        assert!(is_window_style_fullscreen_eligible(0x1600_0000));
        assert!(is_window_style_fullscreen_eligible(0x9400_0000u32 as isize));
    }

    #[test]
    fn zero_content_input_rate_meter_is_off_by_default_and_rate_only() {
        let mut meter = ZeroContentInputRateMeter::default();
        assert!(!meter.is_enabled());

        // Disabled meter ignores ticks completely
        meter.record_activity_tick(1_000);
        meter.record_activity_tick(2_000);
        assert_eq!(meter.sample_count(), 0);
        assert_eq!(meter.events_per_minute(3_000), 0.0);

        // Opt-in counts timestamps in sliding window only
        meter.set_enabled(true);
        meter.record_activity_tick(10_000);
        meter.record_activity_tick(20_000);
        meter.record_activity_tick(30_000);
        assert_eq!(meter.sample_count(), 3);
        assert!((meter.events_per_minute(35_000) - 3.0).abs() < 1e-6);

        // Old events expire cleanly outside 60s window
        assert!((meter.events_per_minute(75_000) - 2.0).abs() < 1e-6);

        // Turning off clears all timestamps immediately
        meter.set_enabled(false);
        assert_eq!(meter.sample_count(), 0);
    }

    #[test]
    fn stealth_and_webview_reload_transitions_are_bounded() {
        let mut ctrl = PowerGuardController::new(false);
        assert!(!ctrl.state().stealth_active);
        assert!(!ctrl.state().idle_input_hook_enabled);

        let s1 = ctrl.toggle_stealth();
        assert!(s1.stealth_active);
        let s2 = ctrl.toggle_stealth();
        assert!(!s2.stealth_active);

        // Fullscreen change emits only on transition
        assert!(ctrl.set_fullscreen_active(false).is_none());
        assert!(ctrl.set_fullscreen_active(true).is_some());
        assert!(ctrl.set_fullscreen_active(true).is_none());

        // WebView2 reload respects cooldown and max retries
        assert!(ctrl.try_record_webview_reload(100).is_some());
        assert!(ctrl.state().webview_reloaded);
        assert!(ctrl.try_record_webview_reload(105).is_none()); // cooldown active
        assert!(ctrl.try_record_webview_reload(120).is_some());
        assert_eq!(ctrl.webview_reload_count(), 2);
    }
}
