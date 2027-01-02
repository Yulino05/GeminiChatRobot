use crate::prefs::is_safe_pack_id;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::fs;
use std::path::{Component, Path, PathBuf};

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AssetPackBundle {
    pub pack_id: String,
    pub manifest: Value,
    pub asset_base_url: String,
    pub is_fallback_static: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub available_packs: Option<Vec<String>>,
}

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
    if dir.components().any(|c| matches!(c, Component::ParentDir)) {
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
        let unreserved = byte.is_ascii_alphanumeric() || matches!(byte, b'-' | b'_' | b'.' | b'~');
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
    let fallback_base =
        path_to_asset_protocol_url(assets_dir).unwrap_or_else(|_| "./assets".to_string());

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

        let missing = dir.path().join("does_not_exist");
        assert!(path_to_asset_protocol_url(&missing).is_err());

        let traversal = dir.path().join("sub").join("..");
        assert!(path_to_asset_protocol_url(&traversal).is_err());
    }
}
