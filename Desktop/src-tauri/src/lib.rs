pub mod assets;
pub mod bridge_proxy;
pub mod commands;
pub mod power_guard;
pub mod prefs;
pub mod state;
pub mod window_win;

pub use assets::{
    build_fallback_static_manifest, load_asset_pack_bundle, path_to_asset_protocol_url,
    resolve_desktop_assets_dir, AssetPackBundle,
};
pub use state::{
    recover_pet_webview, swap_hotkey_with_rollback, AppState, EdgeDockToggleResult,
    StealthToggleResult, EVENT_BRIDGE_CONNECTION, EVENT_BRIDGE_EVENT, EVENT_POWER_STATE,
    EVENT_PREFS_CHANGED,
};

use prefs::DesktopPrefsPatch;
use state::{
    apply_pet_click_through, lock_or_recover, open_panel_internal, register_stealth_hotkey,
    scaled_pet_size_px, spawn_background_monitors, spawn_win32_and_power_monitor,
    toggle_edge_dock_internal, toggle_stealth_internal, window_hwnd_isize,
};
use std::sync::atomic::Ordering;
use std::sync::Arc;
use std::time::Duration;
use tauri::menu::{Menu, MenuItem, PredefinedMenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{AppHandle, Emitter, LogicalSize, Manager, PhysicalPosition, WindowEvent};
use tauri_plugin_global_shortcut::ShortcutState;
use window_win::{
    apply_win11_transparent_dwm, clamp_window_across_monitors, enumerate_monitor_work_areas,
    PET_WINDOW_HEIGHT, PET_WINDOW_WIDTH,
};

const TRAY_ID_MAIN: &str = "muai-pet-tray";
const TRAY_MENU_TOGGLE_VISIBLE: &str = "tray_toggle_visible";
const TRAY_MENU_TOGGLE_DOCK: &str = "tray_toggle_dock";
const TRAY_MENU_OPEN_PANEL: &str = "tray_open_panel";
const TRAY_MENU_TOGGLE_MUTE: &str = "tray_toggle_mute";
const TRAY_MENU_QUIT_PET: &str = "tray_quit_pet";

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

            if let Some(panel) = app.get_webview_window("panel") {
                if let Some(hwnd) = window_hwnd_isize(&panel) {
                    apply_win11_transparent_dwm(hwnd);
                }
                let _ = panel.hide();
                let panel_clone = panel.clone();
                panel.on_window_event(move |event| {
                    if let WindowEvent::CloseRequested { api, .. } = event {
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
            commands::bridge_get_health,
            commands::bridge_get_state,
            commands::bridge_send_chat,
            commands::bridge_feed_pet,
            commands::bridge_send_touch,
            commands::bridge_list_pending_memories,
            commands::bridge_approve_memory,
            commands::bridge_reject_memory,
            commands::bridge_get_doctor_summary,
            commands::bridge_get_turn_traces,
            commands::supervisor_rpc,
            commands::window_set_click_through,
            commands::window_start_drag,
            commands::window_set_position,
            commands::window_toggle_edge_dock,
            commands::window_open_popover,
            commands::window_close_popover,
            commands::window_open_panel,
            commands::window_toggle_stealth,
            commands::prefs_load,
            commands::prefs_save,
            commands::asset_read_pack_manifest,
            commands::power_get_guard_state,
        ])
        .run(tauri::generate_context!())
        .expect("error while running MUAI Desktop Companion");
}

#[cfg(test)]
mod tests {
    use std::fs;
    use std::path::Path;

    #[test]
    fn cargo_toml_enables_custom_protocol_by_default() {
        let cargo_toml =
            fs::read_to_string(Path::new(env!("CARGO_MANIFEST_DIR")).join("Cargo.toml"))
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
