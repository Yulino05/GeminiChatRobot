use super::redaction::REDACTED_PLACEHOLDER;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::fmt;
use std::path::{Path, PathBuf};

pub const PROTOCOL_VERSION: u64 = 1;

/// Discovery payload from `ChatRobot/runtime/desktop_bridge.json`.
#[derive(Clone, PartialEq, Eq)]
pub struct BridgeDiscovery {
    pub protocol_version: u32,
    pub boot_id: String,
    pub pid: u64,
    pub host: String,
    pub port: u16,
    pub token: String,
    pub started_at: i64,
}

impl fmt::Debug for BridgeDiscovery {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("BridgeDiscovery")
            .field("protocol_version", &self.protocol_version)
            .field("boot_id", &self.boot_id)
            .field("pid", &self.pid)
            .field("host", &self.host)
            .field("port", &self.port)
            .field("token", &REDACTED_PLACEHOLDER)
            .field("started_at", &self.started_at)
            .finish()
    }
}

/// Discovery payload from `ChatRobot/runtime/supervisor_ipc.json`.
#[derive(Clone, PartialEq, Eq)]
pub struct SupervisorDiscovery {
    pub protocol_version: u32,
    pub pid: u64,
    pub host: String,
    pub port: u16,
    pub token: String,
}

impl fmt::Debug for SupervisorDiscovery {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("SupervisorDiscovery")
            .field("protocol_version", &self.protocol_version)
            .field("pid", &self.pid)
            .field("host", &self.host)
            .field("port", &self.port)
            .field("token", &REDACTED_PLACEHOLDER)
            .finish()
    }
}

/// Frontend connection event payload (`desktop://bridge-connection`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct BridgeConnectionState {
    pub connected: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub boot_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub reason: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub reconnecting: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub attempt: Option<u32>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub ts: Option<i64>,
}

/// Frontend Supervisor RPC response payload (`SupervisorRpcResponse`).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct SupervisorRpcResponse {
    pub ok: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub result: Option<Value>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub message: Option<String>,
}

/// Strictly validates that `host` is IPv4 loopback (`127.0.0.1`) or `localhost` only.
pub fn is_loopback_host(host: &str) -> bool {
    let normalized = host.trim().to_ascii_lowercase();
    normalized == "127.0.0.1" || normalized == "localhost"
}

fn require_strict_u64(obj: &serde_json::Map<String, Value>, key: &str) -> Result<u64, String> {
    match obj.get(key) {
        Some(Value::Number(num)) => num
            .as_u64()
            .ok_or_else(|| format!("invalid integer field '{key}'")),
        _ => Err(format!("missing or invalid integer field '{key}'")),
    }
}

fn require_strict_i64(obj: &serde_json::Map<String, Value>, key: &str) -> Result<i64, String> {
    match obj.get(key) {
        Some(Value::Number(num)) => num
            .as_i64()
            .ok_or_else(|| format!("invalid integer field '{key}'")),
        _ => Err(format!("missing or invalid integer field '{key}'")),
    }
}

fn require_non_empty_str(obj: &serde_json::Map<String, Value>, key: &str) -> Result<String, String> {
    match obj.get(key) {
        Some(Value::String(s)) => {
            let trimmed = s.trim();
            if trimmed.is_empty() {
                Err(format!("field '{key}' must be non-empty"))
            } else {
                Ok(trimmed.to_string())
            }
        }
        _ => Err(format!("missing or invalid string field '{key}'")),
    }
}

/// Fail-closed parser for `ChatRobot/runtime/desktop_bridge.json`.
pub fn parse_bridge_discovery_str(raw: &str) -> Result<BridgeDiscovery, String> {
    let parsed: Value =
        serde_json::from_str(raw).map_err(|_| "bridge discovery is not valid JSON".to_string())?;
    let obj = parsed
        .as_object()
        .ok_or_else(|| "bridge discovery root must be a JSON object".to_string())?;

    let protocol_version = require_strict_u64(obj, "protocol_version")?;
    if protocol_version != PROTOCOL_VERSION {
        return Err(format!(
            "unsupported bridge protocol_version: {protocol_version}"
        ));
    }

    let boot_id = require_non_empty_str(obj, "boot_id")?;
    let pid = require_strict_u64(obj, "pid")?;
    if pid == 0 {
        return Err("bridge discovery pid must be > 0".to_string());
    }

    let host = require_non_empty_str(obj, "host")?;
    if !is_loopback_host(&host) {
        return Err("bridge discovery host rejected: non-loopback address".to_string());
    }

    let port_u64 = require_strict_u64(obj, "port")?;
    if port_u64 == 0 || port_u64 > 65535 {
        return Err("bridge discovery port out of range (1..=65535)".to_string());
    }

    let token = require_non_empty_str(obj, "token")?;
    let started_at = require_strict_i64(obj, "started_at")?;

    Ok(BridgeDiscovery {
        protocol_version: protocol_version as u32,
        boot_id,
        pid,
        host: host.to_ascii_lowercase(),
        port: port_u64 as u16,
        token,
        started_at,
    })
}

/// Fail-closed parser for `ChatRobot/runtime/supervisor_ipc.json`.
pub fn parse_supervisor_discovery_str(raw: &str) -> Result<SupervisorDiscovery, String> {
    let parsed: Value = serde_json::from_str(raw)
        .map_err(|_| "supervisor discovery is not valid JSON".to_string())?;
    let obj = parsed
        .as_object()
        .ok_or_else(|| "supervisor discovery root must be a JSON object".to_string())?;

    let protocol_version = require_strict_u64(obj, "protocol_version")?;
    if protocol_version != PROTOCOL_VERSION {
        return Err(format!(
            "unsupported supervisor protocol_version: {protocol_version}"
        ));
    }

    let pid = require_strict_u64(obj, "pid")?;
    if pid == 0 {
        return Err("supervisor discovery pid must be > 0".to_string());
    }

    let host = require_non_empty_str(obj, "host")?;
    if !is_loopback_host(&host) {
        return Err("supervisor discovery host rejected: non-loopback address".to_string());
    }

    let port_u64 = require_strict_u64(obj, "port")?;
    if port_u64 == 0 || port_u64 > 65535 {
        return Err("supervisor discovery port out of range (1..=65535)".to_string());
    }

    let token = require_non_empty_str(obj, "token")?;

    Ok(SupervisorDiscovery {
        protocol_version: protocol_version as u32,
        pid,
        host: host.to_ascii_lowercase(),
        port: port_u64 as u16,
        token,
    })
}

/// Resolves the `ChatRobot/runtime` directory by walking standard anchors without ever leaking
/// absolute paths to the frontend.
pub fn resolve_chatrobot_runtime_dir() -> PathBuf {
    if let Ok(explicit) = std::env::var("MUAI_CHATROBOT_ROOT") {
        let p = PathBuf::from(explicit);
        if p.exists() {
            return p.join("runtime");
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
            let candidate = ancestor.join("ChatRobot").join("runtime");
            if candidate.is_dir() || ancestor.join("ChatRobot").join("src").is_dir() {
                return candidate;
            }
            if ancestor.file_name().and_then(|n| n.to_str()) == Some("ChatRobot") {
                return ancestor.join("runtime");
            }
        }
    }

    Path::new("ChatRobot").join("runtime")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn bridge_discovery_validation_is_fail_closed() {
        let valid = r#"{
            "protocol_version": 1,
            "boot_id": "boot-001",
            "pid": 12345,
            "host": "127.0.0.1",
            "port": 54321,
            "token": "secret-token-xyz",
            "started_at": 1798790400
        }"#;
        let parsed = parse_bridge_discovery_str(valid).expect("valid discovery");
        assert_eq!(parsed.protocol_version, 1);
        assert_eq!(parsed.host, "127.0.0.1");
        assert_eq!(parsed.port, 54321);
        assert!(!format!("{parsed:?}").contains("secret-token-xyz"));

        let bad_host = valid.replace("127.0.0.1", "0.0.0.0");
        assert!(parse_bridge_discovery_str(&bad_host).is_err());

        let lan_host = valid.replace("127.0.0.1", "192.168.1.5");
        assert!(parse_bridge_discovery_str(&lan_host).is_err());

        let bad_proto = valid.replace("\"protocol_version\": 1", "\"protocol_version\": 2");
        assert!(parse_bridge_discovery_str(&bad_proto).is_err());

        let bad_port = valid.replace("54321", "0");
        assert!(parse_bridge_discovery_str(&bad_port).is_err());

        let bad_token = valid.replace("secret-token-xyz", "   ");
        assert!(parse_bridge_discovery_str(&bad_token).is_err());
    }

    #[test]
    fn supervisor_discovery_validation_rejects_non_loopback_and_bad_version() {
        let valid = r#"{
            "protocol_version": 1,
            "pid": 4321,
            "host": "localhost",
            "port": 49152,
            "token": "sup-tok-999"
        }"#;
        let parsed = parse_supervisor_discovery_str(valid).expect("valid supervisor discovery");
        assert_eq!(parsed.host, "localhost");
        assert_eq!(parsed.port, 49152);
        assert!(!format!("{parsed:?}").contains("sup-tok-999"));

        let bad_host = valid.replace("localhost", "evil.example.com");
        assert!(parse_supervisor_discovery_str(&bad_host).is_err());

        let missing_pid =
            r#"{"protocol_version": 1, "host": "127.0.0.1", "port": 5000, "token": "abc"}"#;
        assert!(parse_supervisor_discovery_str(missing_pid).is_err());
    }
}
