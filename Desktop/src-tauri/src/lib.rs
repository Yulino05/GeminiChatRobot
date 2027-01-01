pub mod bridge_proxy;
pub mod power_guard;
pub mod prefs;
pub mod window_win;

use bridge_proxy::{BridgeProxy, SupervisorRpcResponse};
use power_guard::{PowerGuardController, PowerGuardState};
use prefs::{is_safe_pack_id, DesktopPrefs, DesktopPrefsPatch, PrefsStore};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::fs;
use std::path::{Component, Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex, MutexGuard};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
use tauri::menu::{Menu, MenuItem, PredefinedMenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{
    AppHandle, Emitter, LogicalPosition, LogicalSize, Manager, PhysicalPosition, State,
    WebviewUrl, WebviewWindow, WebviewWindowBuilder, WindowEvent,
};
use tauri_plugin_global_shortcut::{GlobalShortcutExt, ShortcutState};
use tokio::sync::{watch, Notify};
use window_win::{
    apply_pet_win32_styles, apply_win11_transparent_dwm, clamp_window_across_monitors,
    compute_edge_dock_position, compute_popover_position, detect_edge_dock_snap,
    enumerate_monitor_work_areas, get_cursor_pos, get_window_rect, is_left_mouse_button_down,
    logical_size_to_physical, move_window_no_activate, select_best_work_area,
    AutonomousStrollController, ClickThroughRecoveryState, NativeDragController, NativeDragStep,
    RectI32, StrollStep, WorkArea, EDGE_SNAP_THRESHOLD_PX, PANEL_WINDOW_HEIGHT, PANEL_WINDOW_WIDTH,
    PET_WINDOW_HEIGHT, PET_WINDOW_WIDTH, POPOVER_WINDOW_HEIGHT, POPOVER_WINDOW_WIDTH,
};

pub const EVENT_BRIDGE_EVENT: &str = "desktop://bridge-event";
pub const EVENT_BRIDGE_CONNECTION: &str = "desktop://bridge-connection";
pub const EVENT_POWER_STATE: &str = "desktop://power-state";
pub const EVENT_PREFS_CHANGED: &str = "desktop://prefs-changed";
pub const EVENT_POPOVER_OPEN: &str = "desktop://popover-open";

const TRAY_ID_MAIN: &str = "muai-pet-tray";
const TRAY_MENU_TOGGLE_VISIBLE: &str = "tray_toggle_visible";
const TRAY_MENU_TOGGLE_DOCK: &str = "tray_toggle_dock";
const TRAY_MENU_OPEN_PANEL: &str = "tray_open_panel";
const TRAY_MENU_TOGGLE_MUTE: &str = "tray_toggle_mute";
const TRAY_MENU_QUIT_PET: &str = "tray_quit_pet";

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct EdgeDockToggleResult {
    pub docked: bool,
    pub dock_side: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct StealthToggleResult {
    pub stealth_active: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PopoverOpenPayload {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub tab: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub anchor_x: Option<i32>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub anchor_y: Option<i32>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AssetPackBundle {
    pub pack_id: String,
    pub manifest: Value,
    pub asset_base_url: String,
    pub is_fallback_static: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub available_packs: Option<Vec<String>>,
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
    fn new() -> Self {
        let prefs_store = PrefsStore::new(PrefsStore::default_config_path());
        // Frame-0 synchronous load so window positioning and theme have zero startup flicker.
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

fn lock_or_recover<T>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    mutex.lock().unwrap_or_else(|err| err.into_inner())
}

fn unix_now_secs_u64() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0)
}

fn unix_now_millis_u64() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as u64)
        .unwrap_or(0)
}

#[cfg(windows)]
fn window_hwnd_isize(window: &WebviewWindow) -> Option<isize> {
    window.hwnd().ok().map(|h| h.0 as isize)
}

#[cfg(not(windows))]
fn window_hwnd_isize(_window: &WebviewWindow) -> Option<isize> {
    None
}

fn scaled_pet_size_px(window: &WebviewWindow) -> (i32, i32) {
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

fn apply_pet_click_through(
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

fn toggle_stealth_internal(app: &AppHandle, state: &AppState) -> StealthToggleResult {
    let next_state = {
        let mut guard = lock_or_recover(&state.power_guard);
        guard.toggle_stealth()
    };

    if next_state.stealth_active {
        if let Some(popover) = app.get_webview_window("popover") {
            let _ = popover.hide();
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

fn toggle_edge_dock_internal(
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
    // If already docked and explicitly switching to the opposite side, stay docked on the new side.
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

fn open_panel_internal(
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
        // Notify an already-mounted panel window of the requested tab (safe allowlisted literal).
        let script = format!(
            "window.dispatchEvent(new CustomEvent('muai:panel-tab', {{ detail: {{ tab: '{valid_tab}' }} }}));"
        );
        let _ = panel.eval(&script);
        return Ok(());
    }

    let url = WebviewUrl::App(PathBuf::from(format!("index.html?window=panel&tab={valid_tab}")));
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
            // Hide instead of destroying so reopening is instantaneous and never affects backend.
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

fn register_stealth_hotkey(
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

// ============================================================================
// Frozen Tauri v2 IPC Commands (22 commands, snake_case arguments)
// ============================================================================

#[tauri::command(rename_all = "snake_case")]
async fn bridge_get_health(state: State<'_, Arc<AppState>>) -> Result<Value, String> {
    state.proxy.get_health().await
}

#[tauri::command(rename_all = "snake_case")]
async fn bridge_get_state(state: State<'_, Arc<AppState>>) -> Result<Value, String> {
    state.proxy.get_state().await
}

#[tauri::command(rename_all = "snake_case")]
async fn bridge_send_chat(state: State<'_, Arc<AppState>>, text: String) -> Result<Value, String> {
    state.proxy.send_chat(&text).await
}

#[tauri::command(rename_all = "snake_case")]
async fn bridge_feed_pet(
    state: State<'_, Arc<AppState>>,
    food_name: Option<String>,
) -> Result<Value, String> {
    state.proxy.feed_pet(food_name.as_deref()).await
}

#[tauri::command(rename_all = "snake_case")]
async fn bridge_send_touch(
    state: State<'_, Arc<AppState>>,
    zone: String,
    gesture: String,
    client_ts: Option<i64>,
) -> Result<Value, String> {
    state.proxy.send_touch(&zone, &gesture, client_ts).await
}

#[tauri::command(rename_all = "snake_case")]
async fn bridge_list_pending_memories(
    state: State<'_, Arc<AppState>>,
    limit: Option<u32>,
) -> Result<Value, String> {
    state.proxy.list_pending_memories(limit.unwrap_or(20)).await
}

#[tauri::command(rename_all = "snake_case")]
async fn bridge_approve_memory(
    state: State<'_, Arc<AppState>>,
    candidate_id: i64,
) -> Result<Value, String> {
    state.proxy.approve_memory(candidate_id).await
}

#[tauri::command(rename_all = "snake_case")]
async fn bridge_reject_memory(
    state: State<'_, Arc<AppState>>,
    candidate_id: i64,
) -> Result<Value, String> {
    state.proxy.reject_memory(candidate_id).await
}

#[tauri::command(rename_all = "snake_case")]
async fn bridge_get_doctor_summary(state: State<'_, Arc<AppState>>) -> Result<Value, String> {
    state.proxy.get_doctor_summary().await
}

#[tauri::command(rename_all = "snake_case")]
async fn supervisor_rpc(
    state: State<'_, Arc<AppState>>,
    method: String,
    params: Option<Value>,
) -> Result<SupervisorRpcResponse, String> {
    Ok(state
        .proxy
        .supervisor_rpc(&method, params.unwrap_or_else(|| json!({})))
        .await)
}

#[tauri::command(rename_all = "snake_case")]
fn window_set_click_through(
    app: AppHandle,
    state: State<'_, Arc<AppState>>,
    enabled: bool,
) -> Result<(), String> {
    // Lock click-through OFF while left button is held or native drag is armed/active.
    if enabled
        && (lock_or_recover(&state.native_drag).is_active() || is_left_mouse_button_down())
    {
        return Ok(());
    }
    if let Some(pet) = app.get_webview_window("pet") {
        apply_pet_click_through(&pet, &state, enabled)?;
    }
    Ok(())
}

#[tauri::command(rename_all = "snake_case")]
fn window_start_drag(app: AppHandle, state: State<'_, Arc<AppState>>) -> Result<(), String> {
    let Some(pet) = app.get_webview_window("pet") else {
        return Ok(());
    };
    if lock_or_recover(&state.stroll).pause_and_reset_cooldown(120_000) {
        let _ = pet.eval("window.__muaiNativeStroll?.(false, false, null);");
    }
    let _ = apply_pet_click_through(&pet, &state, false);

    #[cfg(windows)]
    {
        let win_origin = window_hwnd_isize(&pet)
            .and_then(get_window_rect)
            .map(|r| (r.left, r.top))
            .or_else(|| pet.outer_position().ok().map(|p| (p.x, p.y)));
        let cursor = get_cursor_pos();
        if let (Some(origin), Some(cursor_pos)) = (win_origin, cursor) {
            let size = scaled_pet_size_px(&pet);
            let btn_down = is_left_mouse_button_down();
            lock_or_recover(&state.native_drag).arm(
                origin,
                size,
                cursor_pos,
                btn_down,
                unix_now_millis_u64(),
            );
            state.drag_notify.notify_one();
            return Ok(());
        }
    }

    pet.start_dragging()
        .map_err(|_| "failed to start window drag".to_string())
}

#[tauri::command(rename_all = "snake_case")]
fn window_set_position(
    app: AppHandle,
    state: State<'_, Arc<AppState>>,
    x: i32,
    y: i32,
) -> Result<(), String> {
    lock_or_recover(&state.native_drag).cancel();
    let areas = enumerate_monitor_work_areas();
    let (clamped_x, clamped_y) = if let Some(pet) = app.get_webview_window("pet") {
        let (pw, ph) = scaled_pet_size_px(&pet);
        let pos = clamp_window_across_monitors(x, y, pw, ph, &areas);
        let _ = pet.set_position(PhysicalPosition::new(pos.0, pos.1));
        pos
    } else {
        clamp_window_across_monitors(x, y, PET_WINDOW_WIDTH, PET_WINDOW_HEIGHT, &areas)
    };

    let current = lock_or_recover(&state.prefs).clone();
    let updated = state.prefs_store.update_sync(
        &current,
        DesktopPrefsPatch {
            x: Some(clamped_x),
            y: Some(clamped_y),
            ..Default::default()
        },
    )?;
    *lock_or_recover(&state.prefs) = updated.clone();
    let _ = app.emit(EVENT_PREFS_CHANGED, &updated);
    Ok(())
}

#[tauri::command(rename_all = "snake_case")]
fn window_toggle_edge_dock(
    app: AppHandle,
    state: State<'_, Arc<AppState>>,
    side: Option<String>,
) -> Result<EdgeDockToggleResult, String> {
    toggle_edge_dock_internal(&app, &state, side)
}

#[tauri::command(rename_all = "snake_case")]
fn window_open_popover(
    app: AppHandle,
    _state: State<'_, Arc<AppState>>,
    _tab: Option<String>,
    _anchor_x: Option<i32>,
    _anchor_y: Option<i32>,
) -> Result<(), String> {
    // Pure 2-window architecture: route legacy popover calls to the Hakimi Control Center.
    open_panel_internal(&app, Some("interact".to_string()), false)
}

#[tauri::command(rename_all = "snake_case")]
fn window_close_popover(app: AppHandle) -> Result<(), String> {
    // Reliably hides the floating control panel (and any legacy popover) directly in Rust.
    if let Some(panel) = app.get_webview_window("panel") {
        let _ = panel.hide();
    }
    if let Some(popover) = app.get_webview_window("popover") {
        let _ = popover.hide();
    }
    Ok(())
}

#[tauri::command(rename_all = "snake_case")]
async fn window_open_panel(app: AppHandle, tab: Option<String>) -> Result<(), String> {
    let toggle = tab.is_none();
    open_panel_internal(&app, tab, toggle)
}

#[tauri::command(rename_all = "snake_case")]
fn window_toggle_stealth(
    app: AppHandle,
    state: State<'_, Arc<AppState>>,
) -> Result<StealthToggleResult, String> {
    Ok(toggle_stealth_internal(&app, &state))
}

#[tauri::command(rename_all = "snake_case")]
fn prefs_load(state: State<'_, Arc<AppState>>) -> Result<DesktopPrefs, String> {
    Ok(lock_or_recover(&state.prefs).clone())
}

#[tauri::command(rename_all = "snake_case")]
fn prefs_save(
    app: AppHandle,
    state: State<'_, Arc<AppState>>,
    prefs: DesktopPrefsPatch,
) -> Result<DesktopPrefs, String> {
    let current = lock_or_recover(&state.prefs).clone();
    let candidate = current.apply_patch(prefs);
    let hotkey_changed = candidate.stealth_hotkey != current.stealth_hotkey;

    // Validate & register the new hotkey BEFORE persisting prefs so failures never overwrite working prefs.
    if hotkey_changed {
        register_stealth_hotkey(&app, &candidate.stealth_hotkey, Some(&current.stealth_hotkey))?;
    }

    let updated = match state.prefs_store.save_atomic(&candidate) {
        Ok(saved) => saved,
        Err(err) => {
            if hotkey_changed {
                let _ = register_stealth_hotkey(&app, &current.stealth_hotkey, None);
            }
            return Err(err);
        }
    };
    *lock_or_recover(&state.prefs) = updated.clone();

    let power_update = {
        let mut guard = lock_or_recover(&state.power_guard);
        guard.set_dnd_enabled(updated.dnd_enabled)
    };
    if let Some(next_power) = power_update {
        let _ = app.emit(EVENT_POWER_STATE, &next_power);
    }

    let _ = app.emit(EVENT_PREFS_CHANGED, &updated);
    Ok(updated)
}

#[tauri::command(rename_all = "snake_case")]
fn asset_read_pack_manifest(
    app: AppHandle,
    state: State<'_, Arc<AppState>>,
    pack_id: Option<String>,
) -> Result<AssetPackBundle, String> {
    if state.assets_dir.is_dir() {
        let _ = app
            .asset_protocol_scope()
            .allow_directory(&state.assets_dir, true);
    }
    let effective_pack = pack_id
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
        .or_else(|| Some(lock_or_recover(&state.prefs).pack_id.clone()));
    Ok(load_asset_pack_bundle(
        &state.assets_dir,
        effective_pack.as_deref(),
    ))
}

#[tauri::command(rename_all = "snake_case")]
fn power_get_guard_state(state: State<'_, Arc<AppState>>) -> Result<PowerGuardState, String> {
    Ok(lock_or_recover(&state.power_guard).state())
}

// ============================================================================
// Local Asset Pack Loader & Built-In Fallback Manifest
// ============================================================================

/// Resolves `Desktop/assets` without exposing host paths in errors.
pub fn resolve_desktop_assets_dir() -> PathBuf {
    if let Ok(explicit) = std::env::var("MUAI_DESKTOP_ASSETS_DIR") {
        let p = PathBuf::from(explicit);
        if p.is_dir() {
            return p;
        }
    }

    let mut roots: Vec<PathBuf> = Vec::new();
    if let Ok(cwd) = std::env::current_dir() {
        roots.push(cwd);
    }
    if let Ok(exe) = std::env::current_exe() {
        if let Some(parent) = exe.parent() {
            roots.push(parent.to_path_buf());
        }
    }
    roots.push(PathBuf::from(env!("CARGO_MANIFEST_DIR")));

    for start in roots {
        for ancestor in start.ancestors() {
            let desktop_assets = ancestor.join("Desktop").join("assets");
            if desktop_assets.is_dir() {
                return desktop_assets;
            }
            let direct_assets = ancestor.join("assets");
            if direct_assets.join("fallback").is_dir() || direct_assets.join("packs").is_dir() {
                return direct_assets;
            }
        }
    }

    Path::new("Desktop").join("assets")
}

/// Converts an existing local filesystem directory path into a Tauri v2 HTTPS asset protocol URL
/// accepted by `Desktop/src/renderer/decode_worker.ts` (`https://asset.localhost/...`).
/// Rejects paths containing parent traversal (`..`) or nonexistent directories.
pub fn path_to_asset_protocol_url(dir: &Path) -> Result<String, String> {
    if dir
        .components()
        .any(|c| matches!(c, Component::ParentDir))
    {
        return Err("asset directory path contains forbidden parent traversal".to_string());
    }
    if !dir.exists() {
        return Err("asset directory does not exist".to_string());
    }
    let canonical =
        fs::canonicalize(dir).map_err(|_| "failed to canonicalize asset directory".to_string())?;
    let mut raw = canonical.to_string_lossy().replace('\\', "/");
    if let Some(stripped) = raw.strip_prefix("//?/") {
        raw = stripped.to_string();
    }
    let encoded_segments: Vec<String> = raw
        .trim_start_matches('/')
        .split('/')
        .map(percent_encode_segment)
        .collect();
    let joined = encoded_segments.join("/");

    Ok(format!("https://asset.localhost/{joined}"))
}

fn percent_encode_segment(seg: &str) -> String {
    let mut out = String::with_capacity(seg.len());
    for byte in seg.bytes() {
        let unreserved = byte.is_ascii_alphanumeric()
            || matches!(byte, b'-' | b'_' | b'.' | b'~');
        if unreserved {
            out.push(byte as char);
        } else {
            out.push_str(&format!("%{:02X}", byte));
        }
    }
    out
}

/// Scans `<assets_dir>/packs/` for valid pack directories and loads `<pack_id>/manifest.json`,
/// falling back cleanly to the built-in `fallback_static` manifest.
pub fn load_asset_pack_bundle(
    assets_dir: &Path,
    requested_pack_id: Option<&str>,
) -> AssetPackBundle {
    let packs_root = assets_dir.join("packs");
    let mut available_packs: Vec<String> = Vec::new();

    if let Ok(entries) = fs::read_dir(&packs_root) {
        for entry in entries.flatten() {
            let path = entry.path();
            if !path.is_dir() {
                continue;
            }
            let Some(name) = entry.file_name().to_str().map(str::to_string) else {
                continue;
            };
            if is_safe_pack_id(&name) && path.join("manifest.json").is_file() {
                available_packs.push(name);
            }
        }
    }
    available_packs.sort();
    if !available_packs.iter().any(|p| p == "fallback_static") {
        available_packs.push("fallback_static".to_string());
    }

    if let Some(raw_id) = requested_pack_id.map(str::trim).filter(|s| !s.is_empty()) {
        if is_safe_pack_id(raw_id) && raw_id != "fallback_static" {
            let pack_dir = packs_root.join(raw_id);
            let manifest_path = pack_dir.join("manifest.json");
            if let Ok(raw_manifest) = fs::read_to_string(&manifest_path) {
                if let Ok(parsed) = serde_json::from_str::<Value>(&raw_manifest) {
                    let valid_shape = parsed
                        .as_object()
                        .map(|obj| {
                            obj.get("schemaVersion").and_then(Value::as_u64) == Some(1)
                                && obj.get("clips").and_then(Value::as_object).is_some()
                                && obj.get("stateMapping").and_then(Value::as_object).is_some()
                        })
                        .unwrap_or(false);
                    if valid_shape {
                        if let Ok(base_url) = path_to_asset_protocol_url(&pack_dir) {
                            return AssetPackBundle {
                                pack_id: raw_id.to_string(),
                                manifest: parsed,
                                asset_base_url: base_url,
                                is_fallback_static: false,
                                available_packs: Some(available_packs),
                            };
                        }
                    }
                }
            }
        }
    }

    if !available_packs.iter().any(|p| p == "fallback_static") {
        available_packs.push("fallback_static".to_string());
    }
    let fallback_base = path_to_asset_protocol_url(assets_dir)
        .unwrap_or_else(|_| "./assets".to_string());

    AssetPackBundle {
        pack_id: "fallback_static".to_string(),
        manifest: build_fallback_static_manifest(),
        asset_base_url: fallback_base,
        is_fallback_static: true,
        available_packs: Some(available_packs),
    }
}

/// Builds a valid Core-24 `fallback_static` manifest matching `createFallbackStaticManifest()`
/// in `Desktop/src/types/manifest.ts` so `parseAndValidateManifest` always succeeds.
pub fn build_fallback_static_manifest() -> Value {
    const CORE_24_CLIPS: [&str; 24] = [
        "idle",
        "move_step",
        "whisper_daydream",
        "act_yawn",
        "act_nap",
        "click_happy",
        "play_pet_cat",
        "click_shy",
        "act_spin",
        "bal_frown",
        "play_gamer_rage",
        "work_wait",
        "bal_zero",
        "eat_token",
        "eat_snack",
        "drag",
        "click_wave",
        "click_tickle",
        "work_think",
        "work_tool",
        "act_note",
        "act_code",
        "work_result",
        "whisper_screen",
    ];
    const LOOPING: [&str; 14] = [
        "idle",
        "move_step",
        "whisper_daydream",
        "whisper_screen",
        "act_nap",
        "act_code",
        "act_note",
        "drag",
        "work_think",
        "work_tool",
        "work_wait",
        "bal_frown",
        "bal_zero",
        "play_pet_cat",
    ];

    let mut clips = serde_json::Map::new();
    for clip_id in CORE_24_CLIPS {
        let mut spec = serde_json::Map::new();
        spec.insert("files".to_string(), json!(["fallback/idle_placeholder.png"]));
        spec.insert("fps".to_string(), json!(12));
        spec.insert("renderScale".to_string(), json!(1.0));
        spec.insert("renderOffsetY".to_string(), json!(0));
        spec.insert("loop".to_string(), json!(LOOPING.contains(&clip_id)));
        spec.insert("tier".to_string(), json!("core"));
        if clip_id == "act_nap" {
            spec.insert(
                "segments".to_string(),
                json!({
                    "start": { "clip": "act_yawn" },
                    "loop": { "clip": "act_nap" }
                }),
            );
        } else if clip_id == "work_think" {
            spec.insert(
                "segments".to_string(),
                json!({
                    "loop": { "clip": "work_think" },
                    "end": { "clip": "work_result" }
                }),
            );
        }
        clips.insert(clip_id.to_string(), Value::Object(spec));
    }

    json!({
        "schemaVersion": 1,
        "packId": "fallback_static",
        "displayName": "Fallback Static Placeholder",
        "assetKind": "static",
        "tier": "static",
        "frameW": 256,
        "frameH": 256,
        "fallbackIdle": "fallback/idle_placeholder.png",
        "sounds": {
            "alert": "sounds/alert.wav",
            "bonk": "sounds/bonk.wav",
            "hiss": "sounds/hiss.wav",
            "land": "sounds/land.wav",
            "nom": "sounds/nom.wav",
            "nya": "sounds/nya.wav",
            "palm": "sounds/palm.wav"
        },
        "stateMapping": {
            "activity_mode": {
                "活跃": { "primary": "idle", "fallbacks": ["move_step"] },
                "摸鱼": { "primary": "whisper_daydream", "fallbacks": ["play_pet_cat"] },
                "犯困": { "primary": "act_yawn", "fallbacks": ["act_nap"] },
                "休眠": { "primary": "act_nap", "fallbacks": ["act_yawn"] }
            },
            "affect_flavors": {
                "joy_smug": { "primary": "click_happy", "fallbacks": [], "sound": "nya" },
                "warm_cozy": { "primary": "play_pet_cat", "fallbacks": [], "sound": "nya" },
                "flustered": { "primary": "click_shy", "fallbacks": [] },
                "excited": { "primary": "act_spin", "fallbacks": [] },
                "hurt_chain": { "primary": "bal_frown", "fallbacks": [] },
                "angry": { "primary": "play_gamer_rage", "fallbacks": [], "sound": "hiss" },
                "worried": { "primary": "work_wait", "fallbacks": [], "sound": "alert" },
                "down_guilty": { "primary": "bal_zero", "fallbacks": ["bal_frown"] }
            },
            "feed": {
                "default": "eat_token",
                "snack": "eat_snack",
                "sound": "nom",
                "keywords": {
                    "小鱼干": "eat_token",
                    "零食": "eat_snack",
                    "火锅": "eat_snack",
                    "冰淇淋": "eat_snack",
                    "拉面": "eat_snack",
                    "糖葫芦": "eat_snack",
                    "西瓜": "eat_snack",
                    "星光": "eat_token",
                    "token": "eat_token"
                }
            },
            "touch": {
                "drag": "drag",
                "tap": "click_wave",
                "double_tap": "click_happy",
                "stroke": "click_shy",
                "landSound": "land",
                "zones": {
                    "head": { "clip": "click_wave", "sound": "palm" },
                    "cheek": { "clip": "click_shy", "sound": "nya" },
                    "body": { "clip": "click_shy", "sound": "bonk" }
                }
            },
            "background_glint": {
                "think": "work_think",
                "tool": "work_tool",
                "note": "act_note",
                "code": "act_code",
                "result": "work_result"
            },
            "edge_peek": {
                "peek": "whisper_screen",
                "wave": "click_wave"
            }
        },
        "clips": Value::Object(clips)
    })
}

// ============================================================================
// Tray, Window Setup & Runtime Entry
// ============================================================================

fn build_system_tray(app: &AppHandle, state: Arc<AppState>) -> tauri::Result<()> {
    let toggle_visible = MenuItem::with_id(
        app,
        TRAY_MENU_TOGGLE_VISIBLE,
        "显示 / 隐藏桌宠",
        true,
        None::<&str>,
    )?;
    let toggle_dock = MenuItem::with_id(
        app,
        TRAY_MENU_TOGGLE_DOCK,
        "切换侧边贴边探头",
        true,
        None::<&str>,
    )?;
    let open_panel = MenuItem::with_id(
        app,
        TRAY_MENU_OPEN_PANEL,
        "打开主人控制中心",
        true,
        None::<&str>,
    )?;
    let toggle_mute = MenuItem::with_id(
        app,
        TRAY_MENU_TOGGLE_MUTE,
        "切换互动音效静音",
        true,
        None::<&str>,
    )?;
    let separator = PredefinedMenuItem::separator(app)?;
    let quit_pet = MenuItem::with_id(
        app,
        TRAY_MENU_QUIT_PET,
        "仅退出桌宠（不停止后台核心）",
        true,
        None::<&str>,
    )?;

    let menu = Menu::with_items(
        app,
        &[
            &toggle_visible,
            &toggle_dock,
            &open_panel,
            &toggle_mute,
            &separator,
            &quit_pet,
        ],
    )?;

    let state_menu = Arc::clone(&state);
    let state_tray_click = Arc::clone(&state);
    let mut builder = TrayIconBuilder::with_id(TRAY_ID_MAIN)
        .menu(&menu)
        .tooltip("MUAI Desktop Companion")
        .show_menu_on_left_click(false)
        .on_menu_event(move |app_handle, event| match event.id.as_ref() {
            TRAY_MENU_TOGGLE_VISIBLE => {
                let _ = toggle_stealth_internal(app_handle, &state_menu);
            }
            TRAY_MENU_TOGGLE_DOCK => {
                let _ = toggle_edge_dock_internal(app_handle, &state_menu, None);
            }
            TRAY_MENU_OPEN_PANEL => {
                let _ = open_panel_internal(app_handle, Some("interact".to_string()), false);
            }
            TRAY_MENU_TOGGLE_MUTE => {
                let current = lock_or_recover(&state_menu.prefs).clone();
                if let Ok(updated) = state_menu.prefs_store.update_sync(
                    &current,
                    DesktopPrefsPatch {
                        muted: Some(!current.muted),
                        ..Default::default()
                    },
                ) {
                    *lock_or_recover(&state_menu.prefs) = updated.clone();
                    let _ = app_handle.emit(EVENT_PREFS_CHANGED, &updated);
                }
            }
            TRAY_MENU_QUIT_PET => {
                // Strictly exits the desktop companion shell ONLY; never touches Supervisor/backend.
                let _ = state_menu.shutdown_tx.send(true);
                app_handle.exit(0);
            }
            _ => {}
        })
        .on_tray_icon_event(move |tray, event| {
            if let TrayIconEvent::Click {
                button: MouseButton::Left,
                button_state: MouseButtonState::Up,
                ..
            } = event
            {
                let app_handle = tray.app_handle();
                let cleared = lock_or_recover(&state_tray_click.power_guard).set_stealth(false);
                if let Some(next_power) = cleared {
                    let _ = app_handle.emit(EVENT_POWER_STATE, &next_power);
                }
                if let Some(pet) = app_handle.get_webview_window("pet") {
                    let _ = pet.show();
                    let _ = pet.unminimize();
                }
            }
        });

    if let Some(icon) = app.default_window_icon() {
        builder = builder.icon(icon.clone());
    }
    builder.build(app)?;
    Ok(())
}

fn spawn_background_monitors(app: AppHandle, state: Arc<AppState>) {
    // 1. Authenticated WebSocket event proxy & resync loop.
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

fn spawn_win32_and_power_monitor(app: AppHandle, state: Arc<AppState>) {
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
                // Refresh monitor work areas once at drag start so multi-monitor clamp is up to date.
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
                                // Bump move_save_gen so any earlier WindowEvent::Moved debounce skips duplicate writes.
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
                // Autonomous 2D strolling when pet is visible, undocked, awake/unpaused, and overlays are closed.
                if let Some(pet) = app.get_webview_window("pet") {
                    let pet_visible = pet.is_visible().unwrap_or(false);
                    let popover_visible = app
                        .get_webview_window("popover")
                        .map(|w| w.is_visible().unwrap_or(false))
                        .unwrap_or(false);
                    let panel_visible = app
                        .get_webview_window("panel")
                        .map(|w| w.is_visible().unwrap_or(false))
                        .unwrap_or(false);
                    let prefs_snap = lock_or_recover(&state.prefs).clone();
                    let power_snap = lock_or_recover(&state.power_guard).state();
                    let can_stroll = pet_visible
                        && !popover_visible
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
                    // Cursor re-entry recovery for `WS_EX_TRANSPARENT` pet window.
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

            // Fullscreen foreground app check every ~960ms.
            if last_fullscreen_check.elapsed() >= Duration::from_millis(960) {
                last_fullscreen_check = Instant::now();
                cached_areas = enumerate_monitor_work_areas();
                let mut own_hwnds: Vec<isize> = Vec::with_capacity(3);
                for label in ["pet", "popover", "panel"] {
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

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    let app_state = Arc::new(AppState::new());
    let state_for_single_instance = Arc::clone(&app_state);
    let state_for_shortcut = Arc::clone(&app_state);
    let state_for_setup = Arc::clone(&app_state);

    tauri::Builder::default()
        .plugin(tauri_plugin_single_instance::init(move |app, _args, _cwd| {
            let cleared =
                lock_or_recover(&state_for_single_instance.power_guard).set_stealth(false);
            if let Some(next_power) = cleared {
                let _ = app.emit(EVENT_POWER_STATE, &next_power);
            }
            if let Some(pet) = app.get_webview_window("pet") {
                let _ = pet.unminimize();
                let _ = pet.show();
                let _ = pet.set_focus();
            }
        }))
        .plugin(
            tauri_plugin_global_shortcut::Builder::new()
                .with_handler(move |app, _shortcut, event| {
                    if event.state() == ShortcutState::Pressed {
                        let _ = toggle_stealth_internal(app, &state_for_shortcut);
                    }
                })
                .build(),
        )
        .manage(app_state)
        .setup(move |app| {
            let handle = app.handle().clone();

            if state_for_setup.assets_dir.is_dir() {
                let _ = app
                    .asset_protocol_scope()
                    .allow_directory(&state_for_setup.assets_dir, true);
            }

            let initial_prefs = lock_or_recover(&state_for_setup.prefs).clone();

            // Configure pet window (fixed 340x380 logical px, Win32 NoActivate, WorkArea-clamped).
            if let Some(pet) = app.get_webview_window("pet") {
                let _ = pet.set_size(LogicalSize::new(
                    f64::from(PET_WINDOW_WIDTH),
                    f64::from(PET_WINDOW_HEIGHT),
                ));
                let (pw, ph) = scaled_pet_size_px(&pet);
                let areas = enumerate_monitor_work_areas();
                let (clamped_x, clamped_y) = clamp_window_across_monitors(
                    initial_prefs.x,
                    initial_prefs.y,
                    pw,
                    ph,
                    &areas,
                );
                let _ = pet.set_position(PhysicalPosition::new(clamped_x, clamped_y));
                if let Some(hwnd) = window_hwnd_isize(&pet) {
                    apply_win11_transparent_dwm(hwnd);
                }
                let _ = apply_pet_click_through(&pet, &state_for_setup, false);

                let pet_clone = pet.clone();
                let state_move = Arc::clone(&state_for_setup);
                let app_move = handle.clone();
                pet.on_window_event(move |event| match event {
                    WindowEvent::Moved(pos) => {
                        // Ignore Windows minimized offscreen sentinel coordinates (-32000, -32000).
                        if pos.x <= -30_000 || pos.y <= -30_000 {
                            return;
                        }
                        let changed = {
                            let mut guard = lock_or_recover(&state_move.prefs);
                            if guard.x != pos.x || guard.y != pos.y {
                                guard.x = pos.x;
                                guard.y = pos.y;
                                true
                            } else {
                                false
                            }
                        };
                        if changed {
                            // Debounce disk fsyncs & prefs-changed broadcasts while dragging.
                            let gen = state_move.move_save_gen.fetch_add(1, Ordering::SeqCst) + 1;
                            let state_bg = Arc::clone(&state_move);
                            let app_bg = app_move.clone();
                            tauri::async_runtime::spawn(async move {
                                tokio::time::sleep(Duration::from_millis(300)).await;
                                if state_bg.move_save_gen.load(Ordering::SeqCst) != gen {
                                    return;
                                }
                                let snapshot = lock_or_recover(&state_bg.prefs).clone();
                                if let Ok(saved) = state_bg.prefs_store.save_atomic(&snapshot) {
                                    let _ = app_bg.emit(EVENT_PREFS_CHANGED, &saved);
                                }
                            });
                        }
                    }
                    WindowEvent::CloseRequested { api, .. } => {
                        api.prevent_close();
                        let _ = pet_clone.hide();
                    }
                    _ => {}
                });
            }

            // Configure independent focusable popover window (auto-hide on blur / close).
            if let Some(popover) = app.get_webview_window("popover") {
                if let Some(hwnd) = window_hwnd_isize(&popover) {
                    apply_win11_transparent_dwm(hwnd);
                }
                let _ = popover.set_size(LogicalSize::new(
                    f64::from(POPOVER_WINDOW_WIDTH),
                    f64::from(POPOVER_WINDOW_HEIGHT),
                ));
                let _ = popover.set_position(LogicalPosition::new(0.0, 0.0));
                let _ = popover.hide();
                let popover_clone = popover.clone();
                popover.on_window_event(move |event| match event {
                    WindowEvent::Focused(false) => {
                        let _ = popover_clone.hide();
                    }
                    WindowEvent::CloseRequested { api, .. } => {
                        api.prevent_close();
                        let _ = popover_clone.hide();
                    }
                    _ => {}
                });
            }

            // Configure pre-created frameless glass control center window (zero runtime WebView2 COM deadlock).
            if let Some(panel) = app.get_webview_window("panel") {
                if let Some(hwnd) = window_hwnd_isize(&panel) {
                    apply_win11_transparent_dwm(hwnd);
                }
                let _ = panel.hide();
                let panel_clone = panel.clone();
                panel.on_window_event(move |event| {
                    if let WindowEvent::CloseRequested { api, .. } = event {
                        // Hide instead of destroying so reopening is instantaneous and never affects backend.
                        api.prevent_close();
                        let _ = panel_clone.hide();
                    }
                });
            }

            build_system_tray(&handle, Arc::clone(&state_for_setup))?;
            let _ = register_stealth_hotkey(&handle, &initial_prefs.stealth_hotkey, None);
            spawn_background_monitors(handle.clone(), Arc::clone(&state_for_setup));
            spawn_win32_and_power_monitor(handle, Arc::clone(&state_for_setup));

            Ok(())
        })
        .invoke_handler(tauri::generate_handler![
            bridge_get_health,
            bridge_get_state,
            bridge_send_chat,
            bridge_feed_pet,
            bridge_send_touch,
            bridge_list_pending_memories,
            bridge_approve_memory,
            bridge_reject_memory,
            bridge_get_doctor_summary,
            supervisor_rpc,
            window_set_click_through,
            window_start_drag,
            window_set_position,
            window_toggle_edge_dock,
            window_open_popover,
            window_close_popover,
            window_open_panel,
            window_toggle_stealth,
            prefs_load,
            prefs_save,
            asset_read_pack_manifest,
            power_get_guard_state,
        ])
        .run(tauri::generate_context!())
        .expect("error while running MUAI Desktop Companion");
}

#[cfg(test)]
mod tests {
    use super::*;
    use tempfile::tempdir;

    #[test]
    fn fallback_static_manifest_covers_core_24_and_canonical_sounds() {
        let manifest = build_fallback_static_manifest();
        assert_eq!(manifest.get("schemaVersion").and_then(Value::as_u64), Some(1));
        assert_eq!(
            manifest.get("packId").and_then(Value::as_str),
            Some("fallback_static")
        );
        assert_eq!(
            manifest.get("fallbackIdle").and_then(Value::as_str),
            Some("fallback/idle_placeholder.png")
        );
        let clips = manifest
            .get("clips")
            .and_then(Value::as_object)
            .expect("clips object");
        assert_eq!(clips.len(), 24);
        assert!(clips.contains_key("idle"));
        assert!(clips.contains_key("act_nap"));
        assert!(clips.contains_key("work_think"));

        let sounds = manifest
            .get("sounds")
            .and_then(Value::as_object)
            .expect("sounds object");
        assert_eq!(sounds.len(), 7);
    }

    #[test]
    fn asset_pack_loader_reads_valid_pack_and_rejects_traversal() {
        let dir = tempdir().expect("tempdir");
        let pack_dir = dir.path().join("packs").join("demo_pack");
        fs::create_dir_all(&pack_dir).expect("mkdir");
        fs::write(
            pack_dir.join("manifest.json"),
            json!({
                "schemaVersion": 1,
                "packId": "demo_pack",
                "displayName": "Demo Pack",
                "assetKind": "static",
                "frameW": 256,
                "frameH": 256,
                "fallbackIdle": "idle.png",
                "sounds": {},
                "stateMapping": {},
                "clips": {"idle": {"files": ["idle.png"]}}
            })
            .to_string(),
        )
        .expect("write manifest");

        let loaded = load_asset_pack_bundle(dir.path(), Some("demo_pack"));
        assert_eq!(loaded.pack_id, "demo_pack");
        assert!(!loaded.is_fallback_static);
        assert!(loaded.asset_base_url.contains("asset"));
        assert!(loaded
            .available_packs
            .as_ref()
            .unwrap()
            .contains(&"demo_pack".to_string()));
        assert!(loaded
            .available_packs
            .as_ref()
            .unwrap()
            .contains(&"fallback_static".to_string()));

        // Path traversal attempt falls back safely to fallback_static
        let traversal = load_asset_pack_bundle(dir.path(), Some("../secrets"));
        assert_eq!(traversal.pack_id, "fallback_static");
        assert!(traversal.is_fallback_static);
    }

    #[test]
    fn path_to_asset_protocol_url_enforces_https_and_rejects_traversal_or_missing() {
        let dir = tempdir().expect("tempdir");
        let valid_url = path_to_asset_protocol_url(dir.path()).expect("existing dir ok");
        assert!(
            valid_url.starts_with("https://asset.localhost/"),
            "asset URL must unconditionally use https://asset.localhost/, got: {valid_url}"
        );

        // Nonexistent path rejected
        let missing = dir.path().join("does_not_exist");
        assert!(path_to_asset_protocol_url(&missing).is_err());

        // Parent traversal component rejected even if normalized target exists
        let traversal = dir.path().join("sub").join("..");
        assert!(path_to_asset_protocol_url(&traversal).is_err());
    }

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

    #[test]
    fn cargo_toml_enables_custom_protocol_by_default() {
        let cargo_toml = fs::read_to_string(Path::new(env!("CARGO_MANIFEST_DIR")).join("Cargo.toml"))
            .expect("read Cargo.toml");
        assert!(
            cargo_toml.contains("default = [\"custom-protocol\"]"),
            "Desktop Cargo.toml must enable custom-protocol by default so release binaries embed Desktop/dist"
        );
        assert!(
            cargo_toml.contains("custom-protocol = [\"tauri/custom-protocol\"]"),
            "custom-protocol feature must forward tauri/custom-protocol"
        );
    }
}
