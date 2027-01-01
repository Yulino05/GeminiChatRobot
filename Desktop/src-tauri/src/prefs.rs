use serde::{Deserialize, Serialize};
use std::fs;
use std::io::Write;
use std::path::{Path, PathBuf};

pub const MIN_PET_SCALE: f64 = 0.5;
pub const MAX_PET_SCALE: f64 = 2.0;
pub const MIN_COORD: i32 = -32_768;
pub const MAX_COORD: i32 = 32_768;
pub const DEFAULT_STEALTH_HOTKEY: &str = "Ctrl+Shift+H";
pub const DEFAULT_PACK_ID: &str = "catgirl_default";

fn default_x() -> i32 {
    960
}
fn default_y() -> i32 {
    420
}
fn default_scale() -> f64 {
    1.0
}
fn default_docked() -> bool {
    false
}
fn default_dock_side() -> String {
    "right".to_string()
}
fn default_muted() -> bool {
    false
}
fn default_stealth_hotkey() -> String {
    DEFAULT_STEALTH_HOTKEY.to_string()
}
fn default_auto_pause_fullscreen() -> bool {
    true
}
fn default_dnd_enabled() -> bool {
    false
}
fn default_pack_id() -> String {
    DEFAULT_PACK_ID.to_string()
}
fn default_theme_mode() -> String {
    "system".to_string()
}
fn default_night_dim_enabled() -> bool {
    true
}

/// Validates a single-segment pack identifier (`[a-zA-Z0-9_-]{1,64}`).
pub fn is_safe_pack_id(pack_id: &str) -> bool {
    let len = pack_id.len();
    if len == 0 || len > 64 {
        return false;
    }
    pack_id
        .bytes()
        .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
}

/// Validates a hotkey string (trimmed, non-empty, <= 64 chars, printable ASCII).
pub fn sanitize_hotkey(raw: &str) -> String {
    let trimmed = raw.trim();
    if trimmed.is_empty()
        || trimmed.len() > 64
        || !trimmed.bytes().all(|b| (0x20..=0x7e).contains(&b))
    {
        return DEFAULT_STEALTH_HOTKEY.to_string();
    }
    trimmed.to_string()
}

/// Local desktop preferences persisted exclusively in the user's app config directory (`prefs.json`).
/// Never touches `ChatRobot/.env` or any business SQLite database.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct DesktopPrefs {
    #[serde(default = "default_x")]
    pub x: i32,
    #[serde(default = "default_y")]
    pub y: i32,
    #[serde(default = "default_scale")]
    pub scale: f64,
    #[serde(default = "default_docked")]
    pub docked: bool,
    #[serde(default = "default_dock_side")]
    pub dock_side: String,
    #[serde(default = "default_muted")]
    pub muted: bool,
    #[serde(default = "default_stealth_hotkey")]
    pub stealth_hotkey: String,
    #[serde(default = "default_auto_pause_fullscreen")]
    pub auto_pause_fullscreen: bool,
    #[serde(default = "default_dnd_enabled")]
    pub dnd_enabled: bool,
    #[serde(default = "default_pack_id")]
    pub pack_id: String,
    #[serde(default = "default_theme_mode")]
    pub theme_mode: String,
    #[serde(default = "default_night_dim_enabled")]
    pub night_dim_enabled: bool,
}

impl Default for DesktopPrefs {
    fn default() -> Self {
        Self {
            x: default_x(),
            y: default_y(),
            scale: default_scale(),
            docked: default_docked(),
            dock_side: default_dock_side(),
            muted: default_muted(),
            stealth_hotkey: default_stealth_hotkey(),
            auto_pause_fullscreen: default_auto_pause_fullscreen(),
            dnd_enabled: default_dnd_enabled(),
            pack_id: default_pack_id(),
            theme_mode: default_theme_mode(),
            night_dim_enabled: default_night_dim_enabled(),
        }
    }
}

impl DesktopPrefs {
    /// Clamps and normalizes all preference fields in-place.
    pub fn sanitize(&mut self) {
        self.x = self.x.clamp(MIN_COORD, MAX_COORD);
        self.y = self.y.clamp(MIN_COORD, MAX_COORD);

        if !self.scale.is_finite() {
            self.scale = default_scale();
        } else {
            self.scale = self.scale.clamp(MIN_PET_SCALE, MAX_PET_SCALE);
        }

        if self.dock_side != "left" && self.dock_side != "right" {
            self.dock_side = default_dock_side();
        }

        if self.theme_mode != "system" && self.theme_mode != "light" && self.theme_mode != "dark" {
            self.theme_mode = default_theme_mode();
        }

        let trimmed_pack = self.pack_id.trim();
        if is_safe_pack_id(trimmed_pack) {
            self.pack_id = trimmed_pack.to_string();
        } else {
            self.pack_id = default_pack_id();
        }

        self.stealth_hotkey = sanitize_hotkey(&self.stealth_hotkey);
    }

    pub fn sanitized(mut self) -> Self {
        self.sanitize();
        self
    }

    /// Merges a partial patch onto `self` and sanitizes the result.
    pub fn apply_patch(&self, patch: DesktopPrefsPatch) -> Self {
        let mut next = self.clone();
        if let Some(x) = patch.x {
            next.x = x;
        }
        if let Some(y) = patch.y {
            next.y = y;
        }
        if let Some(scale) = patch.scale {
            next.scale = scale;
        }
        if let Some(docked) = patch.docked {
            next.docked = docked;
        }
        if let Some(dock_side) = patch.dock_side {
            next.dock_side = dock_side;
        }
        if let Some(muted) = patch.muted {
            next.muted = muted;
        }
        if let Some(stealth_hotkey) = patch.stealth_hotkey {
            next.stealth_hotkey = stealth_hotkey;
        }
        if let Some(auto_pause_fullscreen) = patch.auto_pause_fullscreen {
            next.auto_pause_fullscreen = auto_pause_fullscreen;
        }
        if let Some(dnd_enabled) = patch.dnd_enabled {
            next.dnd_enabled = dnd_enabled;
        }
        if let Some(pack_id) = patch.pack_id {
            next.pack_id = pack_id;
        }
        if let Some(theme_mode) = patch.theme_mode {
            next.theme_mode = theme_mode;
        }
        if let Some(night_dim_enabled) = patch.night_dim_enabled {
            next.night_dim_enabled = night_dim_enabled;
        }
        next.sanitize();
        next
    }
}

/// Partial update payload matching `Partial<DesktopPrefs>` on the frontend.
#[derive(Debug, Clone, Default, Deserialize)]
pub struct DesktopPrefsPatch {
    pub x: Option<i32>,
    pub y: Option<i32>,
    pub scale: Option<f64>,
    pub docked: Option<bool>,
    pub dock_side: Option<String>,
    pub muted: Option<bool>,
    pub stealth_hotkey: Option<String>,
    pub auto_pause_fullscreen: Option<bool>,
    pub dnd_enabled: Option<bool>,
    pub pack_id: Option<String>,
    pub theme_mode: Option<String>,
    pub night_dim_enabled: Option<bool>,
}

/// Synchronous Frame-0 preferences store backed by an atomic temp-file + rename JSON file.
#[derive(Debug, Clone)]
pub struct PrefsStore {
    path: PathBuf,
}

#[cfg(windows)]
fn to_wide_null(path: &Path) -> Vec<u16> {
    use std::os::windows::ffi::OsStrExt;
    path.as_os_str()
        .encode_wide()
        .chain(std::iter::once(0))
        .collect()
}

/// Atomically replaces `dst_path` with `tmp_path` without ever deleting `dst_path` beforehand.
/// Cleans up `tmp_path` on any failure so the previous valid file is never lost.
#[cfg(windows)]
pub fn replace_file_atomic(tmp_path: &Path, dst_path: &Path) -> Result<(), String> {
    use windows_sys::Win32::Foundation::{GetLastError, ERROR_FILE_NOT_FOUND};
    use windows_sys::Win32::Storage::FileSystem::{
        MoveFileExW, ReplaceFileW, MOVEFILE_REPLACE_EXISTING, MOVEFILE_WRITE_THROUGH,
        REPLACEFILE_WRITE_THROUGH,
    };

    let tmp_w = to_wide_null(tmp_path);
    let dst_w = to_wide_null(dst_path);

    let ok = if dst_path.exists() {
        let replaced = unsafe {
            ReplaceFileW(
                dst_w.as_ptr(),
                tmp_w.as_ptr(),
                std::ptr::null(),
                REPLACEFILE_WRITE_THROUGH,
                std::ptr::null(),
                std::ptr::null(),
            )
        };
        if replaced != 0 {
            true
        } else {
            let err = unsafe { GetLastError() };
            if err == ERROR_FILE_NOT_FOUND {
                unsafe {
                    MoveFileExW(
                        tmp_w.as_ptr(),
                        dst_w.as_ptr(),
                        MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH,
                    ) != 0
                }
            } else {
                false
            }
        }
    } else {
        unsafe {
            MoveFileExW(
                tmp_w.as_ptr(),
                dst_w.as_ptr(),
                MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH,
            ) != 0
        }
    };

    if ok {
        Ok(())
    } else {
        let _ = fs::remove_file(tmp_path);
        Err("failed to atomically replace prefs file".to_string())
    }
}

/// Atomically replaces `dst_path` with `tmp_path` via POSIX `rename` without unlinking `dst_path`.
#[cfg(not(windows))]
pub fn replace_file_atomic(tmp_path: &Path, dst_path: &Path) -> Result<(), String> {
    if fs::rename(tmp_path, dst_path).is_ok() {
        Ok(())
    } else {
        let _ = fs::remove_file(tmp_path);
        Err("failed to atomically replace prefs file".to_string())
    }
}

impl PrefsStore {
    pub fn new(path: PathBuf) -> Self {
        Self { path }
    }

    /// Resolves the default OS-local config path (`<config_dir>/com.muai.desktop.companion/prefs.json`).
    pub fn default_config_path() -> PathBuf {
        let base = dirs::config_dir()
            .or_else(dirs::data_local_dir)
            .unwrap_or_else(std::env::temp_dir);
        base.join("com.muai.desktop.companion").join("prefs.json")
    }

    pub fn path(&self) -> &Path {
        &self.path
    }

    /// Synchronously loads `prefs.json` for Frame-0 startup.
    /// Creates a clean default file if absent; falls back to defaults if JSON is corrupted.
    pub fn load_or_create_sync(&self) -> DesktopPrefs {
        match fs::read_to_string(&self.path) {
            Ok(raw) => match serde_json::from_str::<DesktopPrefs>(&raw) {
                Ok(parsed) => parsed.sanitized(),
                Err(_) => DesktopPrefs::default(),
            },
            Err(err) if err.kind() == std::io::ErrorKind::NotFound => {
                let defaults = DesktopPrefs::default();
                let _ = self.save_atomic(&defaults);
                defaults
            }
            Err(_) => DesktopPrefs::default(),
        }
    }

    /// Atomically persists sanitized preferences via sibling temp file + sync + rename.
    pub fn save_atomic(&self, prefs: &DesktopPrefs) -> Result<DesktopPrefs, String> {
        let clean = prefs.clone().sanitized();
        let parent = self
            .path
            .parent()
            .ok_or_else(|| "invalid prefs path without parent directory".to_string())?;
        fs::create_dir_all(parent).map_err(|_| "failed to create prefs directory".to_string())?;

        let serialized = serde_json::to_vec_pretty(&clean)
            .map_err(|_| "failed to serialize desktop prefs".to_string())?;

        let tmp_name = format!("prefs.{}.tmp", uuid::Uuid::new_v4().simple());
        let tmp_path = parent.join(tmp_name);

        let write_result = (|| -> std::io::Result<()> {
            let mut file = fs::File::create(&tmp_path)?;
            file.write_all(&serialized)?;
            file.sync_all()?;
            Ok(())
        })();

        if write_result.is_err() {
            let _ = fs::remove_file(&tmp_path);
            return Err("failed to write temporary prefs file".to_string());
        }

        replace_file_atomic(&tmp_path, &self.path)?;

        Ok(clean)
    }

    /// Applies a partial patch onto `current`, saves atomically, and returns the persisted prefs.
    pub fn update_sync(
        &self,
        current: &DesktopPrefs,
        patch: DesktopPrefsPatch,
    ) -> Result<DesktopPrefs, String> {
        let next = current.apply_patch(patch);
        self.save_atomic(&next)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use tempfile::tempdir;

    #[test]
    fn default_creation_persists_valid_json() {
        let dir = tempdir().expect("tempdir");
        let path = dir.path().join("nested").join("prefs.json");
        let store = PrefsStore::new(path.clone());

        let loaded = store.load_or_create_sync();
        assert_eq!(loaded, DesktopPrefs::default());
        assert!(path.exists(), "prefs.json should be created on first load");
    }

    #[test]
    fn roundtrip_save_and_partial_patch_merge() {
        let dir = tempdir().expect("tempdir");
        let store = PrefsStore::new(dir.path().join("prefs.json"));

        let initial = store.load_or_create_sync();
        let updated = store
            .update_sync(
                &initial,
                DesktopPrefsPatch {
                    x: Some(120),
                    y: Some(240),
                    scale: Some(1.35),
                    docked: Some(true),
                    dock_side: Some("left".to_string()),
                    muted: Some(true),
                    theme_mode: Some("dark".to_string()),
                    pack_id: Some("custom_pack-01".to_string()),
                    ..Default::default()
                },
            )
            .expect("save should succeed");

        assert_eq!(updated.x, 120);
        assert_eq!(updated.y, 240);
        assert!((updated.scale - 1.35).abs() < 1e-9);
        assert!(updated.docked);
        assert_eq!(updated.dock_side, "left");
        assert!(updated.muted);
        assert_eq!(updated.theme_mode, "dark");
        assert_eq!(updated.pack_id, "custom_pack-01");
        // Untouched fields keep previous values
        assert_eq!(updated.stealth_hotkey, DEFAULT_STEALTH_HOTKEY);
        assert!(updated.auto_pause_fullscreen);

        let reloaded = store.load_or_create_sync();
        assert_eq!(reloaded, updated);
    }

    #[test]
    fn clamping_and_sanitization_reject_unsafe_values() {
        let mut dirty = DesktopPrefs {
            x: 999_999,
            y: -999_999,
            scale: 9.5,
            docked: true,
            dock_side: "top".to_string(),
            muted: false,
            stealth_hotkey: "   ".to_string(),
            auto_pause_fullscreen: true,
            dnd_enabled: false,
            pack_id: "../etc/passwd".to_string(),
            theme_mode: "neon".to_string(),
            night_dim_enabled: true,
        };
        dirty.sanitize();

        assert_eq!(dirty.x, MAX_COORD);
        assert_eq!(dirty.y, MIN_COORD);
        assert_eq!(dirty.scale, MAX_PET_SCALE);
        assert_eq!(dirty.dock_side, "right");
        assert_eq!(dirty.theme_mode, "system");
        assert_eq!(dirty.pack_id, DEFAULT_PACK_ID);
        assert_eq!(dirty.stealth_hotkey, DEFAULT_STEALTH_HOTKEY);

        let mut nan_scale = DesktopPrefs {
            scale: f64::NAN,
            ..Default::default()
        };
        nan_scale.sanitize();
        assert_eq!(nan_scale.scale, 1.0);

        let mut low_scale = DesktopPrefs {
            scale: 0.1,
            ..Default::default()
        };
        low_scale.sanitize();
        assert_eq!(low_scale.scale, MIN_PET_SCALE);
    }

    #[test]
    fn corrupt_json_recovers_with_defaults_and_atomic_write_leaves_no_temp_files() {
        let dir = tempdir().expect("tempdir");
        let path = dir.path().join("prefs.json");
        fs::write(&path, "{ not valid json").expect("write corrupt");

        let store = PrefsStore::new(path.clone());
        let recovered = store.load_or_create_sync();
        assert_eq!(recovered, DesktopPrefs::default());

        let saved = store.save_atomic(&recovered).expect("atomic save");
        assert_eq!(saved, DesktopPrefs::default());

        let entries: Vec<_> = fs::read_dir(dir.path())
            .expect("read_dir")
            .filter_map(|e| e.ok())
            .map(|e| e.file_name().to_string_lossy().to_string())
            .collect();
        assert_eq!(entries, vec!["prefs.json".to_string()]);
    }

    #[test]
    fn atomic_replace_failure_preserves_existing_target_and_cleans_temp_file() {
        let dir = tempdir().expect("tempdir");

        // Case 1: Target path is an existing directory -> atomic replace fails cleanly,
        // directory remains untouched, and zero `.tmp` files are left behind.
        let dir_target = dir.path().join("prefs_as_dir");
        fs::create_dir(&dir_target).expect("mkdir");
        let sentinel = dir_target.join("keep.txt");
        fs::write(&sentinel, "do-not-delete").expect("write sentinel");

        let store_dir = PrefsStore::new(dir_target.clone());
        let err = store_dir.save_atomic(&DesktopPrefs::default());
        assert!(err.is_err(), "replacing a directory must fail");
        assert!(dir_target.is_dir(), "target directory must remain intact");
        assert_eq!(
            fs::read_to_string(&sentinel).expect("sentinel"),
            "do-not-delete"
        );
        let leftovers: Vec<_> = fs::read_dir(dir.path())
            .expect("read_dir")
            .filter_map(|e| e.ok())
            .map(|e| e.file_name().to_string_lossy().to_string())
            .filter(|name| name.ends_with(".tmp"))
            .collect();
        assert!(leftovers.is_empty(), "no temp files may remain: {leftovers:?}");

        // Case 2: Valid existing prefs.json is untouched when replacement source fails.
        let prefs_path = dir.path().join("prefs.json");
        let original = DesktopPrefs {
            x: 321,
            y: 654,
            ..Default::default()
        };
        let store = PrefsStore::new(prefs_path.clone());
        store.save_atomic(&original).expect("initial save");
        let original_bytes = fs::read_to_string(&prefs_path).expect("read original");

        let missing_tmp = dir.path().join("prefs.missing.tmp");
        assert!(replace_file_atomic(&missing_tmp, &prefs_path).is_err());
        assert_eq!(
            fs::read_to_string(&prefs_path).expect("read after failed replace"),
            original_bytes
        );
    }
}
