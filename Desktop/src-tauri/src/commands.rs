use crate::assets::{load_asset_pack_bundle, AssetPackBundle};
use crate::bridge_proxy::SupervisorRpcResponse;
use crate::power_guard::PowerGuardState;
use crate::prefs::{DesktopPrefs, DesktopPrefsPatch};
use crate::state::{
    apply_pet_click_through, lock_or_recover, open_panel_internal, register_stealth_hotkey,
    scaled_pet_size_px, toggle_edge_dock_internal, toggle_stealth_internal, unix_now_millis_u64,
    window_hwnd_isize, AppState, EdgeDockToggleResult, StealthToggleResult, EVENT_POWER_STATE,
    EVENT_PREFS_CHANGED,
};
use crate::window_win::{
    clamp_window_across_monitors, enumerate_monitor_work_areas, get_cursor_pos, get_window_rect,
    is_left_mouse_button_down, PET_WINDOW_HEIGHT, PET_WINDOW_WIDTH,
};
use serde_json::{json, Value};
use std::sync::Arc;
use tauri::{AppHandle, Emitter, Manager, PhysicalPosition, State};

// ============================================================================
// Frozen Tauri v2 IPC Commands (23 commands, snake_case arguments)
// ============================================================================

#[tauri::command(rename_all = "snake_case")]
pub async fn bridge_get_health(state: State<'_, Arc<AppState>>) -> Result<Value, String> {
    state.proxy.get_health().await
}

#[tauri::command(rename_all = "snake_case")]
pub async fn bridge_get_state(state: State<'_, Arc<AppState>>) -> Result<Value, String> {
    state.proxy.get_state().await
}

#[tauri::command(rename_all = "snake_case")]
pub async fn bridge_send_chat(
    state: State<'_, Arc<AppState>>,
    text: String,
) -> Result<Value, String> {
    state.proxy.send_chat(&text).await
}

#[tauri::command(rename_all = "snake_case")]
pub async fn bridge_feed_pet(
    state: State<'_, Arc<AppState>>,
    food_name: Option<String>,
) -> Result<Value, String> {
    state.proxy.feed_pet(food_name.as_deref()).await
}

#[tauri::command(rename_all = "snake_case")]
pub async fn bridge_send_touch(
    state: State<'_, Arc<AppState>>,
    zone: String,
    gesture: String,
    client_ts: Option<i64>,
) -> Result<Value, String> {
    state.proxy.send_touch(&zone, &gesture, client_ts).await
}

#[tauri::command(rename_all = "snake_case")]
pub async fn bridge_list_pending_memories(
    state: State<'_, Arc<AppState>>,
    limit: Option<u32>,
) -> Result<Value, String> {
    state.proxy.list_pending_memories(limit.unwrap_or(20)).await
}

#[tauri::command(rename_all = "snake_case")]
pub async fn bridge_approve_memory(
    state: State<'_, Arc<AppState>>,
    candidate_id: i64,
) -> Result<Value, String> {
    state.proxy.approve_memory(candidate_id).await
}

#[tauri::command(rename_all = "snake_case")]
pub async fn bridge_reject_memory(
    state: State<'_, Arc<AppState>>,
    candidate_id: i64,
) -> Result<Value, String> {
    state.proxy.reject_memory(candidate_id).await
}

#[tauri::command(rename_all = "snake_case")]
pub async fn bridge_get_doctor_summary(state: State<'_, Arc<AppState>>) -> Result<Value, String> {
    state.proxy.get_doctor_summary().await
}

#[tauri::command(rename_all = "snake_case")]
pub async fn bridge_get_turn_traces(
    state: State<'_, Arc<AppState>>,
    limit: Option<u32>,
) -> Result<Value, String> {
    state.proxy.get_turn_traces(limit.unwrap_or(50)).await
}

#[tauri::command(rename_all = "snake_case")]
pub async fn supervisor_rpc(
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
pub fn window_set_click_through(
    app: AppHandle,
    state: State<'_, Arc<AppState>>,
    enabled: bool,
) -> Result<(), String> {
    if enabled && (lock_or_recover(&state.native_drag).is_active() || is_left_mouse_button_down()) {
        return Ok(());
    }
    if let Some(pet) = app.get_webview_window("pet") {
        apply_pet_click_through(&pet, &state, enabled)?;
    }
    Ok(())
}

#[tauri::command(rename_all = "snake_case")]
pub fn window_start_drag(app: AppHandle, state: State<'_, Arc<AppState>>) -> Result<(), String> {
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
pub fn window_set_position(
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
pub fn window_toggle_edge_dock(
    app: AppHandle,
    state: State<'_, Arc<AppState>>,
    side: Option<String>,
) -> Result<EdgeDockToggleResult, String> {
    toggle_edge_dock_internal(&app, &state, side)
}

#[tauri::command(rename_all = "snake_case")]
pub fn window_open_popover(
    app: AppHandle,
    _state: State<'_, Arc<AppState>>,
    _tab: Option<String>,
    _anchor_x: Option<i32>,
    _anchor_y: Option<i32>,
) -> Result<(), String> {
    open_panel_internal(&app, Some("interact".to_string()), false)
}

#[tauri::command(rename_all = "snake_case")]
pub fn window_close_popover(app: AppHandle) -> Result<(), String> {
    if let Some(panel) = app.get_webview_window("panel") {
        let _ = panel.hide();
    }
    Ok(())
}

#[tauri::command(rename_all = "snake_case")]
pub async fn window_open_panel(app: AppHandle, tab: Option<String>) -> Result<(), String> {
    let toggle = tab.is_none();
    open_panel_internal(&app, tab, toggle)
}

#[tauri::command(rename_all = "snake_case")]
pub fn window_toggle_stealth(
    app: AppHandle,
    state: State<'_, Arc<AppState>>,
) -> Result<StealthToggleResult, String> {
    Ok(toggle_stealth_internal(&app, &state))
}

#[tauri::command(rename_all = "snake_case")]
pub fn prefs_load(state: State<'_, Arc<AppState>>) -> Result<DesktopPrefs, String> {
    Ok(lock_or_recover(&state.prefs).clone())
}

#[tauri::command(rename_all = "snake_case")]
pub fn prefs_save(
    app: AppHandle,
    state: State<'_, Arc<AppState>>,
    prefs: DesktopPrefsPatch,
) -> Result<DesktopPrefs, String> {
    let current = lock_or_recover(&state.prefs).clone();
    let candidate = current.apply_patch(prefs);
    let hotkey_changed = candidate.stealth_hotkey != current.stealth_hotkey;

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
pub fn asset_read_pack_manifest(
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
pub fn power_get_guard_state(state: State<'_, Arc<AppState>>) -> Result<PowerGuardState, String> {
    Ok(lock_or_recover(&state.power_guard).state())
}
