use crate::assets::resolve_desktop_assets_dir;
use crate::bridge_proxy::BridgeProxy;
use crate::power_guard::{self, PowerGuardController};
use crate::prefs::{DesktopPrefs, DesktopPrefsPatch, PrefsStore};
use crate::window_win::{
    apply_pet_win32_styles, apply_win11_transparent_dwm, compute_edge_dock_position,
    compute_popover_position, detect_edge_dock_snap, enumerate_monitor_work_areas, get_cursor_pos,
    get_window_rect, is_left_mouse_button_down, logical_size_to_physical, move_window_no_activate,
    select_best_work_area, AutonomousStrollController, ClickThroughRecoveryState,
    NativeDragController, NativeDragStep, RectI32, StrollStep, WorkArea, EDGE_SNAP_THRESHOLD_PX,
    PANEL_WINDOW_HEIGHT, PANEL_WINDOW_WIDTH, PET_WINDOW_HEIGHT, PET_WINDOW_WIDTH,
};
use serde::{Deserialize, Serialize};
use std::path::PathBuf;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex, MutexGuard};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
use tauri::{
    AppHandle, Emitter, Manager, PhysicalPosition, WebviewUrl, WebviewWindow,
    WebviewWindowBuilder, WindowEvent,
};
use tauri_plugin_global_shortcut::GlobalShortcutExt;
use tokio::sync::{watch, Notify};

pub const EVENT_BRIDGE_EVENT: &str = "desktop://bridge-event";
pub const EVENT_BRIDGE_CONNECTION: &str = "desktop://bridge-connection";
pub const EVENT_POWER_STATE: &str = "desktop://power-state";
pub const EVENT_PREFS_CHANGED: &str = "desktop://prefs-changed";

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct EdgeDockToggleResult {
    pub docked: bool,
    pub dock_side: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct StealthToggleResult {
    pub stealth_active: bool,
}

pub struct AppState {
    pub proxy: BridgeProxy,
    pub prefs_store: PrefsStore,
    pub prefs: Mutex<DesktopPrefs>,
    pub power_guard: Mutex<PowerGuardController>,
    pub click_through_recovery: Mutex<ClickThroughRecoveryState>,
    pub native_drag: Mutex<NativeDragController>,
    pub stroll: Mutex<AutonomousStrollController>,
    pub drag_notify: Arc<Notify>,
    pub assets_dir: PathBuf,
    pub shutdown_tx: watch::Sender<bool>,
    pub move_save_gen: AtomicU64,
}

impl AppState {
    pub(crate) fn new() -> Self {
        let prefs_store = PrefsStore::new(PrefsStore::default_config_path());
        let initial_prefs = prefs_store.load_or_create_sync();
        let power_guard = PowerGuardController::new(initial_prefs.dnd_enabled);
        let (shutdown_tx, _rx) = watch::channel(false);

        Self {
            proxy: BridgeProxy::from_discovered_runtime_dir(),
            prefs_store,
            prefs: Mutex::new(initial_prefs),
            power_guard: Mutex::new(power_guard),
            click_through_recovery: Mutex::new(ClickThroughRecoveryState::default()),
            native_drag: Mutex::new(NativeDragController::default()),
            stroll: Mutex::new(AutonomousStrollController::default()),
            drag_notify: Arc::new(Notify::new()),
            assets_dir: resolve_desktop_assets_dir(),
            shutdown_tx,
            move_save_gen: AtomicU64::new(0),
        }
    }
}

pub(crate) fn lock_or_recover<T>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    mutex.lock().unwrap_or_else(|err| err.into_inner())
}

pub(crate) fn unix_now_secs_u64() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0)
}

pub(crate) fn unix_now_millis_u64() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as u64)
        .unwrap_or(0)
}

#[cfg(windows)]
pub(crate) fn window_hwnd_isize(window: &WebviewWindow) -> Option<isize> {
    window.hwnd().ok().map(|h| h.0 as isize)
}

#[cfg(not(windows))]
pub(crate) fn window_hwnd_isize(_window: &WebviewWindow) -> Option<isize> {
    None
}

pub(crate) fn scaled_pet_size_px(window: &WebviewWindow) -> (i32, i32) {
    if let Ok(outer) = window.outer_size() {
        if outer.width > 0 && outer.height > 0 {
            return (outer.width as i32, outer.height as i32);
        }
    }
    let scale = window.scale_factor().unwrap_or(1.0);
    (
        (f64::from(PET_WINDOW_WIDTH) * scale).round() as i32,
        (f64::from(PET_WINDOW_HEIGHT) * scale).round() as i32,
    )
}

pub(crate) fn apply_pet_click_through(
    pet: &WebviewWindow,
    state: &AppState,
    enabled: bool,
) -> Result<(), String> {
    pet.set_ignore_cursor_events(enabled)
        .map_err(|_| "failed to update cursor event pass-through".to_string())?;
    if let Some(hwnd) = window_hwnd_isize(pet) {
        if let Err(err) = apply_pet_win32_styles(hwnd, enabled) {
            let _ = pet.set_ignore_cursor_events(!enabled);
            return Err(err);
        }
    }
    lock_or_recover(&state.click_through_recovery).set_click_through(enabled, get_cursor_pos());
    Ok(())
}

pub(crate) fn toggle_stealth_internal(app: &AppHandle, state: &AppState) -> StealthToggleResult {
    let next_state = {
        let mut guard = lock_or_recover(&state.power_guard);
        guard.toggle_stealth()
    };

    if next_state.stealth_active {
        if let Some(panel) = app.get_webview_window("panel") {
            let _ = panel.hide();
        }
        if let Some(pet) = app.get_webview_window("pet") {
            let _ = pet.hide();
        }
    } else if let Some(pet) = app.get_webview_window("pet") {
        let _ = pet.show();
        let click_through = lock_or_recover(&state.click_through_recovery).click_through_enabled;
        let _ = apply_pet_click_through(&pet, state, click_through);
    }

    let _ = app.emit(EVENT_POWER_STATE, &next_state);
    StealthToggleResult {
        stealth_active: next_state.stealth_active,
    }
}

pub(crate) fn toggle_edge_dock_internal(
    app: &AppHandle,
    state: &AppState,
    side: Option<String>,
) -> Result<EdgeDockToggleResult, String> {
    let current = lock_or_recover(&state.prefs).clone();
    let explicit_side = match side.as_deref() {
        Some("left") => Some("left".to_string()),
        Some("right") => Some("right".to_string()),
        _ => None,
    };
    let target_side = explicit_side
        .clone()
        .unwrap_or_else(|| current.dock_side.clone());
    let next_docked = match explicit_side {
        Some(ref s) if current.docked && s != &current.dock_side => true,
        _ => !current.docked,
    };

    let mut next_x = current.x;
    let mut next_y = current.y;

    if let Some(pet) = app.get_webview_window("pet") {
        let (pw, ph) = scaled_pet_size_px(&pet);
        let cur_pos = pet
            .outer_position()
            .map(|p| (p.x, p.y))
            .unwrap_or((current.x, current.y));
        let areas = enumerate_monitor_work_areas();
        let best_area = select_best_work_area(cur_pos.0, cur_pos.1, pw, ph, &areas)
            .unwrap_or_else(|| WorkArea::new(0, 0, 1920, 1040));
        let (dx, dy) = compute_edge_dock_position(
            cur_pos.0,
            cur_pos.1,
            pw,
            ph,
            next_docked,
            &target_side,
            best_area,
        );
        next_x = dx;
        next_y = dy;
        let _ = pet.set_position(PhysicalPosition::new(dx, dy));
    }

    let updated = state.prefs_store.update_sync(
        &current,
        DesktopPrefsPatch {
            x: Some(next_x),
            y: Some(next_y),
            docked: Some(next_docked),
            dock_side: Some(target_side.clone()),
            ..Default::default()
        },
    )?;

    *lock_or_recover(&state.prefs) = updated.clone();
    let _ = app.emit(EVENT_PREFS_CHANGED, &updated);

    Ok(EdgeDockToggleResult {
        docked: updated.docked,
        dock_side: updated.dock_side,
    })
}

fn scaled_panel_size_px(window: &WebviewWindow) -> (i32, i32) {
    if let Ok(outer) = window.outer_size() {
        if outer.width > 0 && outer.height > 0 {
            return (outer.width as i32, outer.height as i32);
        }
    }
    let scale = window.scale_factor().unwrap_or(1.0);
    (
        (f64::from(PANEL_WINDOW_WIDTH) * scale).round() as i32,
        (f64::from(PANEL_WINDOW_HEIGHT) * scale).round() as i32,
    )
}

fn position_panel_near_pet(app: &AppHandle, panel: &WebviewWindow) {
    let scale = panel.scale_factor().unwrap_or(1.0);
    let areas = enumerate_monitor_work_areas();
    let pet_rect = app.get_webview_window("pet").and_then(|pet| {
        let pos = pet.outer_position().ok()?;
        let (pw, ph) = scaled_pet_size_px(&pet);
        Some(RectI32::from_pos_size(pos.x, pos.y, pw, ph))
    });
    let Some(pet_rect) = pet_rect else {
        return;
    };
    let (panel_w, panel_h) = scaled_panel_size_px(panel);
    let best_area = select_best_work_area(
        pet_rect.left,
        pet_rect.top,
        pet_rect.width(),
        pet_rect.height(),
        &areas,
    )
    .unwrap_or_else(|| {
        let (fw, fh) = logical_size_to_physical(1920, 1040, scale);
        WorkArea::new(0, 0, fw, fh)
    });
    let (px, py) = compute_popover_position(pet_rect, panel_w, panel_h, None, best_area);
    let _ = panel.set_position(PhysicalPosition::new(px, py));
}

pub(crate) fn open_panel_internal(
    app: &AppHandle,
    tab: Option<String>,
    toggle_if_visible: bool,
) -> Result<(), String> {
    if let Some(popover) = app.get_webview_window("popover") {
        let _ = popover.hide();
    }

    let valid_tab = match tab.as_deref() {
        Some("interact") => "interact",
        Some("overview") => "overview",
        Some("models") => "models",
        Some("memory") => "memory",
        Some("config") => "config",
        Some("logs") => "logs",
        Some("settings") => "settings",
        _ => "interact",
    };

    if let Some(panel) = app.get_webview_window("panel") {
        let already_visible = panel.is_visible().unwrap_or(false);
        if toggle_if_visible && already_visible {
            let _ = panel.hide();
            return Ok(());
        }
        if !already_visible {
            position_panel_near_pet(app, &panel);
        }
        let _ = panel.unminimize();
        let _ = panel.show();
        let _ = panel.set_focus();
        let script = format!(
            "window.dispatchEvent(new CustomEvent('muai:panel-tab', {{ detail: {{ tab: '{valid_tab}' }} }}));"
        );
        let _ = panel.eval(&script);
        return Ok(());
    }

    let url = WebviewUrl::App(PathBuf::from(format!(
        "index.html?window=panel&tab={valid_tab}"
    )));
    let panel = WebviewWindowBuilder::new(app, "panel", url)
        .title("MUAI 主人控制中心")
        .use_https_scheme(true)
        .inner_size(f64::from(PANEL_WINDOW_WIDTH), f64::from(PANEL_WINDOW_HEIGHT))
        .resizable(true)
        .decorations(false)
        .transparent(true)
        .always_on_top(true)
        .shadow(false)
        .skip_taskbar(false)
        .visible(true)
        .build()
        .map_err(|_| "failed to open control center window".to_string())?;

    if let Some(hwnd) = window_hwnd_isize(&panel) {
        apply_win11_transparent_dwm(hwnd);
    }
    position_panel_near_pet(app, &panel);

    let panel_clone = panel.clone();
    panel.on_window_event(move |event| {
        if let WindowEvent::CloseRequested { api, .. } = event {
            api.prevent_close();
            let _ = panel_clone.hide();
        }
    });

    Ok(())
}

/// Bounded WebView2 recovery helper: reloads the pet WebView surface without exceeding session caps.
pub fn recover_pet_webview(app: &AppHandle, state: &AppState) -> bool {
    let next_state = {
        let mut guard = lock_or_recover(&state.power_guard);
        guard.try_record_webview_reload(unix_now_secs_u64())
    };
    let Some(updated) = next_state else {
        return false;
    };
    if let Some(pet) = app.get_webview_window("pet") {
        let _ = pet.eval("window.location.reload()");
    }
    let _ = app.emit(EVENT_POWER_STATE, &updated);
    true
}

/// Pure testable hotkey swapper that restores `previous` if registering `next` fails.
pub fn swap_hotkey_with_rollback<FReg, FUnreg>(
    previous: Option<&str>,
    next: &str,
    mut register_fn: FReg,
    mut unregister_fn: FUnreg,
) -> Result<(), String>
where
    FReg: FnMut(&str) -> Result<(), String>,
    FUnreg: FnMut() -> Result<(), String>,
{
    unregister_fn()?;
    match register_fn(next) {
        Ok(()) => Ok(()),
        Err(err) => {
            if let Some(prev) = previous.map(str::trim).filter(|p| !p.is_empty()) {
                let _ = register_fn(prev);
            }
            Err(err)
        }
    }
}

pub(crate) fn register_stealth_hotkey(
    app: &AppHandle,
    new_hotkey: &str,
    previous_hotkey: Option<&str>,
) -> Result<(), String> {
    let gs = app.global_shortcut();
    swap_hotkey_with_rollback(
        previous_hotkey,
        new_hotkey,
        |hk| {
            gs.register(hk)
                .map_err(|_| format!("failed to register global stealth hotkey '{hk}'"))
        },
        || {
            gs.unregister_all()
                .map_err(|_| "failed to unregister previous stealth hotkey".to_string())
        },
    )
}

pub(crate) fn spawn_background_monitors(app: AppHandle, state: Arc<AppState>) {
    let ws_app = app.clone();
    let ws_proxy = state.proxy.clone();
    let ws_shutdown = state.shutdown_tx.subscribe();
    tauri::async_runtime::spawn(async move {
        ws_proxy
            .run_ws_loop(
                ws_shutdown,
                1_000,
                15_000,
                move |conn_state| {
                    let _ = ws_app.emit(EVENT_BRIDGE_CONNECTION, &conn_state);
                },
                move |envelope| {
                    let _ = app.emit(EVENT_BRIDGE_EVENT, &envelope);
                },
            )
            .await;
    });
}

pub(crate) fn spawn_win32_and_power_monitor(app: AppHandle, state: Arc<AppState>) {
    let mut shutdown_rx = state.shutdown_tx.subscribe();
    let drag_notify = Arc::clone(&state.drag_notify);
    tauri::async_runtime::spawn(async move {
        let mut last_recovery_check = Instant::now();
        let mut last_fullscreen_check = Instant::now();
        let mut last_drag_eval = Instant::now();
        let mut cached_areas = enumerate_monitor_work_areas();
        let mut was_drag_active = false;
        let mut last_stroll_facing_left: Option<bool> = None;

        loop {
            let drag_active = lock_or_recover(&state.native_drag).is_active();
            let stroll_active = lock_or_recover(&state.stroll).is_active();
            let step_ms = if drag_active {
                8
            } else if stroll_active {
                16
            } else {
                60
            };

            tokio::select! {
                _ = tokio::time::sleep(Duration::from_millis(step_ms)) => {}
                _ = drag_notify.notified() => {}
                _ = shutdown_rx.changed() => {
                    if *shutdown_rx.borrow() {
                        break;
                    }
                }
            }

            let drag_now = lock_or_recover(&state.native_drag).is_active();
            if drag_now && !was_drag_active {
                cached_areas = enumerate_monitor_work_areas();
            }
            was_drag_active = drag_now;

            if drag_now {
                if let Some(pet) = app.get_webview_window("pet") {
                    if let (Some(hwnd), Some(cursor)) = (window_hwnd_isize(&pet), get_cursor_pos())
                    {
                        let btn_down = is_left_mouse_button_down();
                        let (step, vel, magnet, dizzy, is_dragging) = {
                            let mut guard = lock_or_recover(&state.native_drag);
                            let step = guard.poll(
                                cursor,
                                btn_down,
                                &cached_areas,
                                unix_now_millis_u64(),
                            );
                            let vel = guard.smoothed_velocity();
                            let magnet = guard.magnet_side();
                            let dizzy = guard.take_shake_dizzy();
                            let is_dragging = guard.is_dragging();
                            (step, vel, magnet, dizzy, is_dragging)
                        };

                        if dizzy {
                            let _ = pet.eval("window.__muaiNativeShakeDizzy?.();");
                        }

                        if is_dragging && last_drag_eval.elapsed() >= Duration::from_millis(16) {
                            last_drag_eval = Instant::now();
                            let vx = if vel.0.is_finite() { vel.0 } else { 0.0 };
                            let vy = if vel.1.is_finite() { vel.1 } else { 0.0 };
                            let magnet_js = match magnet {
                                Some("left") => "'left'",
                                Some("right") => "'right'",
                                _ => "null",
                            };
                            let script = format!(
                                "window.__muaiNativeDragFrame?.({vx:.2}, {vy:.2}, {magnet_js});"
                            );
                            let _ = pet.eval(&script);
                        }

                        match step {
                            NativeDragStep::MoveTo(nx, ny) => {
                                if !move_window_no_activate(hwnd, nx, ny) {
                                    let _ = pet.set_position(PhysicalPosition::new(nx, ny));
                                }
                            }
                            NativeDragStep::FinishedMoved(fx, fy) => {
                                was_drag_active = false;
                                let vx = if vel.0.is_finite() { vel.0 } else { 0.0 };
                                let vy = if vel.1.is_finite() { vel.1 } else { 0.0 };
                                let end_script = format!(
                                    "window.__muaiNativeDragEnd?.({vx:.2}, {vy:.2});"
                                );
                                let _ = pet.eval(&end_script);

                                let (pw, ph) = scaled_pet_size_px(&pet);
                                let scale = pet.scale_factor().unwrap_or(1.0);
                                let snap_thresh =
                                    (f64::from(EDGE_SNAP_THRESHOLD_PX) * scale).round() as i32;
                                let snap = detect_edge_dock_snap(
                                    fx,
                                    fy,
                                    pw,
                                    ph,
                                    &cached_areas,
                                    snap_thresh,
                                );
                                let updated = {
                                    let mut guard = lock_or_recover(&state.prefs);
                                    if let Some((side, sx, sy)) = snap {
                                        if sx != fx || sy != fy {
                                            if !move_window_no_activate(hwnd, sx, sy) {
                                                let _ = pet
                                                    .set_position(PhysicalPosition::new(sx, sy));
                                            }
                                        }
                                        guard.x = sx;
                                        guard.y = sy;
                                        guard.docked = true;
                                        guard.dock_side = side;
                                    } else {
                                        guard.x = fx;
                                        guard.y = fy;
                                        guard.docked = false;
                                    }
                                    guard.clone()
                                };
                                state.move_save_gen.fetch_add(1, Ordering::SeqCst);
                                if let Ok(saved) = state.prefs_store.save_atomic(&updated) {
                                    let _ = app.emit(EVENT_PREFS_CHANGED, &saved);
                                }
                            }
                            NativeDragStep::CancelledUnmoved => {
                                was_drag_active = false;
                            }
                            NativeDragStep::Idle => {}
                        }
                    }
                }
            } else {
                if let Some(pet) = app.get_webview_window("pet") {
                    let pet_visible = pet.is_visible().unwrap_or(false);
                    let panel_visible = app
                        .get_webview_window("panel")
                        .map(|w| w.is_visible().unwrap_or(false))
                        .unwrap_or(false);
                    let prefs_snap = lock_or_recover(&state.prefs).clone();
                    let power_snap = lock_or_recover(&state.power_guard).state();
                    let can_stroll = pet_visible
                        && !panel_visible
                        && !prefs_snap.docked
                        && !power_snap.stealth_active
                        && !(prefs_snap.auto_pause_fullscreen && power_snap.fullscreen_active)
                        && !is_left_mouse_button_down();

                    if let Some(hwnd) = window_hwnd_isize(&pet) {
                        if let Some(pet_rect) = get_window_rect(hwnd) {
                            let scale = pet.scale_factor().unwrap_or(1.0);
                            let step = lock_or_recover(&state.stroll).tick(
                                can_stroll,
                                (pet_rect.left, pet_rect.top),
                                (pet_rect.width(), pet_rect.height()),
                                &cached_areas,
                                scale,
                                unix_now_millis_u64(),
                            );
                            match step {
                                StrollStep::MoveTo {
                                    x,
                                    y,
                                    facing_left,
                                    bounced_side,
                                } => {
                                    if !move_window_no_activate(hwnd, x, y) {
                                        let _ = pet.set_position(PhysicalPosition::new(x, y));
                                    }
                                    if last_stroll_facing_left != Some(facing_left)
                                        || bounced_side.is_some()
                                    {
                                        last_stroll_facing_left = Some(facing_left);
                                        let side_js = match bounced_side {
                                            Some("left") => "'left'",
                                            Some("right") => "'right'",
                                            Some("top") => "'top'",
                                            Some("bottom") => "'bottom'",
                                            _ => "null",
                                        };
                                        let script = format!(
                                            "window.__muaiNativeStroll?.(true, {facing_left}, {side_js});"
                                        );
                                        let _ = pet.eval(&script);
                                    }
                                }
                                StrollStep::Stopped { x, y } => {
                                    last_stroll_facing_left = None;
                                    let _ = pet.eval(
                                        "window.__muaiNativeStroll?.(false, false, null);",
                                    );
                                    let updated = {
                                        let mut guard = lock_or_recover(&state.prefs);
                                        guard.x = x;
                                        guard.y = y;
                                        guard.clone()
                                    };
                                    state.move_save_gen.fetch_add(1, Ordering::SeqCst);
                                    let _ = state.prefs_store.save_atomic(&updated);
                                }
                                StrollStep::Idle => {}
                            }
                        }
                    }
                }

                if last_recovery_check.elapsed() >= Duration::from_millis(55) {
                    last_recovery_check = Instant::now();
                    if let Some(pet) = app.get_webview_window("pet") {
                        if pet.is_visible().unwrap_or(false) {
                            if let (Some(hwnd), Some(cursor)) =
                                (window_hwnd_isize(&pet), get_cursor_pos())
                            {
                                if let Some(pet_rect) = get_window_rect(hwnd) {
                                    let force_untransparent = is_left_mouse_button_down()
                                        && lock_or_recover(&state.click_through_recovery)
                                            .click_through_enabled;
                                    let needs_recover = force_untransparent
                                        || lock_or_recover(&state.click_through_recovery)
                                            .needs_recovery_for_cursor(cursor, pet_rect);
                                    if needs_recover
                                        && apply_pet_click_through(&pet, &state, false).is_ok()
                                    {
                                        lock_or_recover(&state.click_through_recovery)
                                            .mark_recovered();
                                    }
                                }
                            }
                        }
                    }
                }
            }

            if last_fullscreen_check.elapsed() >= Duration::from_millis(960) {
                last_fullscreen_check = Instant::now();
                cached_areas = enumerate_monitor_work_areas();
                let mut own_hwnds: Vec<isize> = Vec::with_capacity(2);
                for label in ["pet", "panel"] {
                    if let Some(win) = app.get_webview_window(label) {
                        if let Some(hwnd) = window_hwnd_isize(&win) {
                            own_hwnds.push(hwnd);
                        }
                    }
                }
                let fs_active = power_guard::detect_foreground_fullscreen(&own_hwnds);
                let changed =
                    lock_or_recover(&state.power_guard).set_fullscreen_active(fs_active);
                if let Some(next_power) = changed {
                    let _ = app.emit(EVENT_POWER_STATE, &next_power);
                }
            }
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn swap_hotkey_with_rollback_preserves_previous_on_failure() {
        use std::cell::RefCell;

        let active = RefCell::new(Some("Ctrl+Shift+H".to_string()));
        let events = RefCell::new(Vec::<String>::new());

        let err = swap_hotkey_with_rollback(
            Some("Ctrl+Shift+H"),
            "Invalid+Key+Combo",
            |hk| {
                events.borrow_mut().push(format!("reg:{hk}"));
                if hk == "Invalid+Key+Combo" {
                    Err("conflict".to_string())
                } else {
                    *active.borrow_mut() = Some(hk.to_string());
                    Ok(())
                }
            },
            || {
                events.borrow_mut().push("unreg_all".to_string());
                *active.borrow_mut() = None;
                Ok(())
            },
        );

        assert!(err.is_err());
        assert_eq!(active.borrow().as_deref(), Some("Ctrl+Shift+H"));
        assert_eq!(
            *events.borrow(),
            vec!["unreg_all", "reg:Invalid+Key+Combo", "reg:Ctrl+Shift+H"]
        );
    }

    #[test]
    fn lock_or_recover_survives_poisoned_mutex() {
        let shared = Arc::new(Mutex::new(42u32));
        let poisoned = Arc::clone(&shared);
        let _ = std::thread::spawn(move || {
            let mut g = poisoned.lock().unwrap();
            *g = 99;
            panic!("intentional poison");
        })
        .join();

        assert!(shared.is_poisoned());
        assert_eq!(*lock_or_recover(&shared), 99);
    }
}
