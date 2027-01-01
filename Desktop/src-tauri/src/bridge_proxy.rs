use futures_util::StreamExt;
use reqwest::header::{AUTHORIZATION, CONTENT_TYPE};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::fmt;
use std::fs;
use std::path::{Path, PathBuf};
use std::time::{Duration, SystemTime, UNIX_EPOCH};
use tokio::sync::watch;
use tokio_tungstenite::tungstenite::client::IntoClientRequest;
use tokio_tungstenite::tungstenite::http::header::{HeaderValue, AUTHORIZATION as WS_AUTHORIZATION};
use tokio_tungstenite::tungstenite::Message;

pub const PROTOCOL_VERSION: u64 = 1;
pub const MAX_CHAT_TEXT_CHARS: usize = 2000;
pub const MAX_FOOD_NAME_CHARS: usize = 64;

const DEFAULT_HTTP_TIMEOUT_SECS: u64 = 8;
const CHAT_HTTP_TIMEOUT_SECS: u64 = 65;
const SUPERVISOR_HTTP_TIMEOUT_SECS: u64 = 6;
const REDACTED_PLACEHOLDER: &str = "<redacted>";
const REDACTED_PATH_PLACEHOLDER: &str = "<path>";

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

fn is_token_char(b: u8) -> bool {
    b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.' | b'+' | b'/' | b'=')
}

fn is_path_char(b: u8) -> bool {
    !b.is_ascii_whitespace()
        && !matches!(
            b,
            b'"' | b'\'' | b'`' | b',' | b';' | b')' | b']' | b'}' | b'<' | b'>'
        )
}

fn redact_bearer_tokens(input: &str) -> String {
    let bytes = input.as_bytes();
    let lower = input.to_ascii_lowercase();
    let lower_bytes = lower.as_bytes();
    let mut out = String::with_capacity(input.len());
    let mut i = 0;
    while i < bytes.len() {
        if i + 7 <= lower_bytes.len() && &lower_bytes[i..i + 7] == b"bearer " {
            let boundary_ok = i == 0 || !bytes[i - 1].is_ascii_alphanumeric();
            if boundary_ok {
                out.push_str("Bearer ");
                let mut j = i + 7;
                while j < bytes.len() && bytes[j] == b' ' {
                    j += 1;
                }
                let start = j;
                while j < bytes.len() && is_token_char(bytes[j]) {
                    j += 1;
                }
                if j > start {
                    out.push_str(REDACTED_PLACEHOLDER);
                    i = j;
                    continue;
                }
            }
        }
        let ch = input[i..].chars().next().unwrap();
        out.push(ch);
        i += ch.len_utf8();
    }
    out
}

fn redact_cookie_headers(input: &str) -> String {
    let mut lines: Vec<String> = Vec::new();
    for line in input.split('\n') {
        let lower = line.to_ascii_lowercase();
        let mut rewritten = line.to_string();
        for marker in ["set-cookie:", "cookie:"] {
            if let Some(pos) = lower.find(marker) {
                let boundary_ok = pos == 0 || !lower.as_bytes()[pos - 1].is_ascii_alphanumeric();
                if boundary_ok {
                    let prefix = &line[..pos + marker.len()];
                    rewritten = format!("{prefix} {REDACTED_PLACEHOLDER}");
                    break;
                }
            }
        }
        lines.push(rewritten);
    }
    lines.join("\n")
}

fn redact_prefixed_keys(input: &str) -> String {
    let bytes = input.as_bytes();
    let mut out = String::with_capacity(input.len());
    let mut i = 0;
    while i < bytes.len() {
        let boundary_ok = i == 0 || !bytes[i - 1].is_ascii_alphanumeric();
        if boundary_ok {
            let matched_prefix = if i + 3 <= bytes.len() && &bytes[i..i + 3] == b"sk-" {
                Some(3usize)
            } else if i + 4 <= bytes.len() && &bytes[i..i + 4] == b"AIza" {
                Some(4usize)
            } else {
                None
            };
            if let Some(plen) = matched_prefix {
                let mut j = i + plen;
                while j < bytes.len() && is_token_char(bytes[j]) {
                    j += 1;
                }
                if j >= i + plen + 6 {
                    out.push_str(REDACTED_PLACEHOLDER);
                    i = j;
                    continue;
                }
            }
        }
        let ch = input[i..].chars().next().unwrap();
        out.push(ch);
        i += ch.len_utf8();
    }
    out
}

fn redact_absolute_paths(input: &str) -> String {
    let bytes = input.as_bytes();
    let mut out = String::with_capacity(input.len());
    let mut i = 0;
    while i < bytes.len() {
        let boundary_ok = i == 0 || !bytes[i - 1].is_ascii_alphanumeric();

        // Windows drive paths: C:\... or D:/...
        if boundary_ok
            && i + 3 <= bytes.len()
            && bytes[i].is_ascii_alphabetic()
            && bytes[i + 1] == b':'
            && (bytes[i + 2] == b'\\' || bytes[i + 2] == b'/')
        {
            let mut j = i + 3;
            while j < bytes.len() && is_path_char(bytes[j]) {
                j += 1;
            }
            out.push_str(REDACTED_PATH_PLACEHOLDER);
            i = j;
            continue;
        }

        // UNC paths: \\server\share...
        if boundary_ok
            && i + 3 <= bytes.len()
            && bytes[i] == b'\\'
            && bytes[i + 1] == b'\\'
            && bytes[i + 2].is_ascii_alphanumeric()
        {
            let mut j = i + 2;
            while j < bytes.len() && is_path_char(bytes[j]) {
                j += 1;
            }
            out.push_str(REDACTED_PATH_PLACEHOLDER);
            i = j;
            continue;
        }

        // Unix absolute paths under common host roots
        if boundary_ok && bytes[i] == b'/' {
            let rest = &input[i..];
            let unix_roots = [
                "/home/", "/Users/", "/etc/", "/var/", "/tmp/", "/opt/", "/root/", "/mnt/",
            ];
            if unix_roots.iter().any(|root| rest.starts_with(root)) {
                let mut j = i + 1;
                while j < bytes.len() && is_path_char(bytes[j]) {
                    j += 1;
                }
                out.push_str(REDACTED_PATH_PLACEHOLDER);
                i = j;
                continue;
            }
        }

        let ch = input[i..].chars().next().unwrap();
        out.push(ch);
        i += ch.len_utf8();
    }
    out
}

/// Strictly sanitizes error messages and logs before they can reach frontend UI or logs:
/// strips active Bearer tokens, `Bearer ...`, `sk-...`/`AIza...`, Cookie headers, and host paths.
pub fn redact_sensitive_text(text: &str, active_tokens: &[&str]) -> String {
    let mut sanitized = text.to_string();
    for token in active_tokens {
        if !token.is_empty() {
            sanitized = sanitized.replace(token, REDACTED_PLACEHOLDER);
        }
    }
    sanitized = redact_bearer_tokens(&sanitized);
    sanitized = redact_cookie_headers(&sanitized);
    sanitized = redact_prefixed_keys(&sanitized);
    sanitized = redact_absolute_paths(&sanitized);
    sanitized
}

/// Recursively sanitizes all string keys & values inside a JSON value.
pub fn redact_json_value(value: Value, active_tokens: &[&str]) -> Value {
    match value {
        Value::String(s) => Value::String(redact_sensitive_text(&s, active_tokens)),
        Value::Array(items) => Value::Array(
            items
                .into_iter()
                .map(|item| redact_json_value(item, active_tokens))
                .collect(),
        ),
        Value::Object(map) => {
            let mut next = serde_json::Map::with_capacity(map.len());
            for (k, v) in map {
                next.insert(
                    redact_sensitive_text(&k, active_tokens),
                    redact_json_value(v, active_tokens),
                );
            }
            Value::Object(next)
        }
        other => other,
    }
}

/// Decision produced by `WsResyncTracker` for an incoming WebSocket envelope.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ResyncDecision {
    IgnoreStale,
    AcceptEvent,
    ResyncRequired {
        reason: &'static str,
        forward_event: bool,
    },
}

/// Pure, deterministic `(boot_id, event_seq)` resync tracker for the Rust WebSocket proxy.
#[derive(Debug, Clone, Default)]
pub struct WsResyncTracker {
    last_boot_id: Option<String>,
    last_event_seq: Option<u64>,
    has_snapshot: bool,
    needs_resync: bool,
}

impl WsResyncTracker {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn last_boot_id(&self) -> Option<&str> {
        self.last_boot_id.as_deref()
    }

    pub fn last_event_seq(&self) -> Option<u64> {
        self.last_event_seq
    }

    pub fn needs_resync(&self) -> bool {
        self.needs_resync
    }

    /// Marks that a full `GET /api/v1/state` snapshot was applied and clears pending resync state.
    /// Rejects older same-boot snapshots (`event_seq < prev_seq`) even while `needs_resync` is true.
    pub fn apply_snapshot(&mut self, boot_id: &str, event_seq: u64) {
        let same_boot = self.last_boot_id.as_deref() == Some(boot_id);
        if same_boot {
            if let Some(prev_seq) = self.last_event_seq {
                if event_seq < prev_seq {
                    return;
                }
            }
        }
        self.last_boot_id = Some(boot_id.to_string());
        self.last_event_seq = Some(event_seq);
        self.has_snapshot = true;
        self.needs_resync = false;
    }

    /// Evaluates an incoming WS `DesktopEventEnvelope` JSON object.
    pub fn evaluate_event(&mut self, envelope: &Value) -> ResyncDecision {
        let Some(boot_id) = envelope.get("boot_id").and_then(Value::as_str) else {
            self.needs_resync = true;
            return ResyncDecision::ResyncRequired {
                reason: "malformed_envelope",
                forward_event: false,
            };
        };
        let Some(event_seq) = envelope.get("event_seq").and_then(Value::as_u64) else {
            self.needs_resync = true;
            return ResyncDecision::ResyncRequired {
                reason: "malformed_envelope",
                forward_event: false,
            };
        };
        let event_type = envelope
            .get("type")
            .and_then(Value::as_str)
            .unwrap_or_default();
        let is_invalidated = event_type == "state_updated"
            && envelope
                .get("payload")
                .and_then(|p| p.get("invalidated"))
                .and_then(Value::as_bool)
                == Some(true);

        if !self.has_snapshot {
            self.last_boot_id = Some(boot_id.to_string());
            self.last_event_seq = Some(event_seq);
            self.needs_resync = true;
            return ResyncDecision::ResyncRequired {
                reason: "initial_snapshot_missing",
                forward_event: !is_invalidated,
            };
        }

        if self.last_boot_id.as_deref() != Some(boot_id) {
            self.last_boot_id = Some(boot_id.to_string());
            self.last_event_seq = Some(event_seq);
            self.needs_resync = true;
            return ResyncDecision::ResyncRequired {
                reason: "boot_id_changed",
                forward_event: !is_invalidated,
            };
        }

        // Always drop stale/duplicate same-boot events before pending_resync_retry.
        if let Some(prev_seq) = self.last_event_seq {
            if event_seq <= prev_seq {
                return ResyncDecision::IgnoreStale;
            }
        }

        if self.needs_resync {
            self.last_event_seq = Some(event_seq);
            return ResyncDecision::ResyncRequired {
                reason: "pending_resync_retry",
                forward_event: !is_invalidated,
            };
        }

        let prev_seq = self.last_event_seq.unwrap_or(0);
        if event_seq > prev_seq.saturating_add(1) {
            self.last_event_seq = Some(event_seq);
            self.needs_resync = true;
            return ResyncDecision::ResyncRequired {
                reason: "event_seq_gap",
                forward_event: !is_invalidated,
            };
        }

        self.last_event_seq = Some(event_seq);
        if is_invalidated {
            self.needs_resync = true;
            return ResyncDecision::ResyncRequired {
                reason: "state_invalidated",
                forward_event: false,
            };
        }

        ResyncDecision::AcceptEvent
    }
}

/// Computes bounded exponential backoff in milliseconds (`base * 2^(attempt-1)` capped at `max`).
pub fn compute_backoff_ms(attempt: u32, base_ms: u64, max_ms: u64) -> u64 {
    let shift = attempt.saturating_sub(1).min(10);
    let factor = 1u64 << shift;
    base_ms.saturating_mul(factor).min(max_ms.max(base_ms))
}

fn unix_now_secs() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0)
}

/// Authenticated loopback-only HTTP & WebSocket proxy to `DesktopBridgeServer` and `Supervisor`.
#[derive(Clone)]
pub struct BridgeProxy {
    bridge_discovery_path: PathBuf,
    supervisor_discovery_path: PathBuf,
    http_client: reqwest::Client,
}

impl BridgeProxy {
    pub fn new(bridge_discovery_path: PathBuf, supervisor_discovery_path: PathBuf) -> Self {
        let http_client = reqwest::Client::builder()
            .no_proxy()
            .timeout(Duration::from_secs(DEFAULT_HTTP_TIMEOUT_SECS))
            .build()
            .expect("loopback HTTP client should initialize");
        Self {
            bridge_discovery_path,
            supervisor_discovery_path,
            http_client,
        }
    }

    /// Resolves `ChatRobot/runtime/{desktop_bridge,supervisor_ipc}.json` from workspace / executable context.
    pub fn from_discovered_runtime_dir() -> Self {
        let runtime_dir = resolve_chatrobot_runtime_dir();
        Self::new(
            runtime_dir.join("desktop_bridge.json"),
            runtime_dir.join("supervisor_ipc.json"),
        )
    }

    pub fn read_bridge_discovery(&self) -> Result<BridgeDiscovery, String> {
        let raw = fs::read_to_string(&self.bridge_discovery_path)
            .map_err(|_| "bridge discovery file unavailable".to_string())?;
        parse_bridge_discovery_str(&raw)
    }

    pub fn read_supervisor_discovery(&self) -> Result<SupervisorDiscovery, String> {
        let raw = fs::read_to_string(&self.supervisor_discovery_path)
            .map_err(|_| "supervisor discovery file unavailable".to_string())?;
        parse_supervisor_discovery_str(&raw)
    }

    async fn bridge_request(
        &self,
        method: reqwest::Method,
        path_and_query: &str,
        body: Option<Value>,
        timeout: Duration,
    ) -> Result<Value, String> {
        let discovery = self.read_bridge_discovery()?;
        let url = format!(
            "http://{}:{}{}",
            discovery.host, discovery.port, path_and_query
        );
        let auth_header = format!("Bearer {}", discovery.token);
        let active_tokens = [discovery.token.as_str()];

        let mut req = self
            .http_client
            .request(method, &url)
            .timeout(timeout)
            .header(AUTHORIZATION, auth_header);

        if let Some(payload) = body {
            req = req
                .header(CONTENT_TYPE, "application/json")
                .json(&payload);
        }

        let resp = req
            .send()
            .await
            .map_err(|err| redact_sensitive_text(&format!("bridge request failed: {err}"), &active_tokens))?;

        let status = resp.status();
        let text = resp
            .text()
            .await
            .map_err(|err| redact_sensitive_text(&format!("bridge read failed: {err}"), &active_tokens))?;

        let parsed: Value = serde_json::from_str(&text).map_err(|_| {
            redact_sensitive_text(
                &format!("bridge returned invalid JSON (HTTP {})", status.as_u16()),
                &active_tokens,
            )
        })?;
        let sanitized = redact_json_value(parsed, &active_tokens);

        if !status.is_success() {
            let msg = sanitized
                .get("message")
                .and_then(Value::as_str)
                .or_else(|| sanitized.get("error").and_then(Value::as_str))
                .unwrap_or("bridge request rejected");
            return Err(redact_sensitive_text(
                &format!("bridge HTTP {}: {}", status.as_u16(), msg),
                &active_tokens,
            ));
        }

        Ok(sanitized)
    }

    pub async fn get_health(&self) -> Result<Value, String> {
        self.bridge_request(
            reqwest::Method::GET,
            "/api/v1/health",
            None,
            Duration::from_secs(DEFAULT_HTTP_TIMEOUT_SECS),
        )
        .await
    }

    pub async fn get_state(&self) -> Result<Value, String> {
        self.bridge_request(
            reqwest::Method::GET,
            "/api/v1/state",
            None,
            Duration::from_secs(DEFAULT_HTTP_TIMEOUT_SECS),
        )
        .await
    }

    pub async fn send_chat(&self, raw_text: &str) -> Result<Value, String> {
        let trimmed = raw_text.trim();
        if trimmed.is_empty() {
            return Err("message text cannot be empty".to_string());
        }
        if trimmed.chars().count() > MAX_CHAT_TEXT_CHARS {
            return Err(format!(
                "message text exceeds {MAX_CHAT_TEXT_CHARS} characters"
            ));
        }
        self.bridge_request(
            reqwest::Method::POST,
            "/api/v1/chat/send",
            Some(json!({ "text": trimmed })),
            Duration::from_secs(CHAT_HTTP_TIMEOUT_SECS),
        )
        .await
    }

    pub async fn feed_pet(&self, food_name: Option<&str>) -> Result<Value, String> {
        let cleaned = food_name
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(|s| s.chars().take(MAX_FOOD_NAME_CHARS).collect::<String>());
        let body = match cleaned {
            Some(food) => json!({ "food_name": food }),
            None => json!({}),
        };
        self.bridge_request(
            reqwest::Method::POST,
            "/api/v1/actions/feed",
            Some(body),
            Duration::from_secs(DEFAULT_HTTP_TIMEOUT_SECS),
        )
        .await
    }

    pub async fn send_touch(
        &self,
        zone: &str,
        gesture: &str,
        client_ts: Option<i64>,
    ) -> Result<Value, String> {
        if !matches!(zone, "head" | "cheek" | "body") {
            return Err("invalid touch zone".to_string());
        }
        if !matches!(gesture, "tap" | "double_tap" | "stroke") {
            return Err("invalid touch gesture".to_string());
        }
        let mut map = serde_json::Map::new();
        map.insert("zone".to_string(), json!(zone));
        map.insert("gesture".to_string(), json!(gesture));
        if let Some(ts) = client_ts {
            map.insert("client_ts".to_string(), json!(ts));
        }
        self.bridge_request(
            reqwest::Method::POST,
            "/api/v1/events/touch",
            Some(Value::Object(map)),
            Duration::from_secs(DEFAULT_HTTP_TIMEOUT_SECS),
        )
        .await
    }

    pub async fn list_pending_memories(&self, limit: u32) -> Result<Value, String> {
        let safe_limit = limit.clamp(1, 20);
        self.bridge_request(
            reqwest::Method::GET,
            &format!("/api/v1/memory/pending?limit={safe_limit}"),
            None,
            Duration::from_secs(DEFAULT_HTTP_TIMEOUT_SECS),
        )
        .await
    }

    pub async fn approve_memory(&self, candidate_id: i64) -> Result<Value, String> {
        if candidate_id <= 0 {
            return Err("candidate_id must be a positive integer".to_string());
        }
        self.bridge_request(
            reqwest::Method::POST,
            "/api/v1/memory/approve",
            Some(json!({ "candidate_id": candidate_id })),
            Duration::from_secs(DEFAULT_HTTP_TIMEOUT_SECS),
        )
        .await
    }

    pub async fn reject_memory(&self, candidate_id: i64) -> Result<Value, String> {
        if candidate_id <= 0 {
            return Err("candidate_id must be a positive integer".to_string());
        }
        self.bridge_request(
            reqwest::Method::POST,
            "/api/v1/memory/reject",
            Some(json!({ "candidate_id": candidate_id })),
            Duration::from_secs(DEFAULT_HTTP_TIMEOUT_SECS),
        )
        .await
    }

    pub async fn get_doctor_summary(&self) -> Result<Value, String> {
        self.bridge_request(
            reqwest::Method::GET,
            "/api/v1/doctor/summary",
            None,
            Duration::from_secs(DEFAULT_HTTP_TIMEOUT_SECS),
        )
        .await
    }

    /// Calls `POST /rpc` on `ChatRobot/runtime/supervisor_ipc.json` matching `muai_ipc_client.py`.
    pub async fn supervisor_rpc(&self, method: &str, params: Value) -> SupervisorRpcResponse {
        let normalized_method = method.trim();
        if normalized_method.is_empty() {
            return SupervisorRpcResponse {
                ok: false,
                result: None,
                error: Some("invalid_request".to_string()),
                message: Some("method must be a non-empty string".to_string()),
            };
        }
        let params_obj = match params {
            Value::Null => json!({}),
            Value::Object(_) => params,
            _ => {
                return SupervisorRpcResponse {
                    ok: false,
                    result: None,
                    error: Some("invalid_request".to_string()),
                    message: Some("params must be a JSON object".to_string()),
                };
            }
        };

        let discovery = match self.read_supervisor_discovery() {
            Ok(d) => d,
            Err(err) => {
                let code = if !self.supervisor_discovery_path.exists() {
                    "discovery_missing"
                } else {
                    "discovery_invalid"
                };
                return SupervisorRpcResponse {
                    ok: false,
                    result: None,
                    error: Some(code.to_string()),
                    message: Some(redact_sensitive_text(&err, &[])),
                };
            }
        };

        let active_tokens = [discovery.token.as_str()];
        let request_id = uuid::Uuid::new_v4().simple().to_string();
        let url = format!("http://{}:{}/rpc", discovery.host, discovery.port);
        let body = json!({
            "protocol_version": PROTOCOL_VERSION,
            "request_id": request_id,
            "method": normalized_method,
            "params": params_obj,
        });

        let resp = match self
            .http_client
            .post(&url)
            .timeout(Duration::from_secs(SUPERVISOR_HTTP_TIMEOUT_SECS))
            .header(AUTHORIZATION, format!("Bearer {}", discovery.token))
            .header(CONTENT_TYPE, "application/json")
            .json(&body)
            .send()
            .await
        {
            Ok(r) => r,
            Err(err) => {
                let code = if err.is_timeout() {
                    "timeout"
                } else {
                    "discovery_stale"
                };
                return SupervisorRpcResponse {
                    ok: false,
                    result: None,
                    error: Some(code.to_string()),
                    message: Some(redact_sensitive_text(
                        &format!("supervisor request failed: {err}"),
                        &active_tokens,
                    )),
                };
            }
        };

        let status = resp.status();
        let raw_text = match resp.text().await {
            Ok(t) => t,
            Err(err) => {
                return SupervisorRpcResponse {
                    ok: false,
                    result: None,
                    error: Some("protocol_error".to_string()),
                    message: Some(redact_sensitive_text(
                        &format!("failed to read supervisor response: {err}"),
                        &active_tokens,
                    )),
                };
            }
        };

        let parsed: Value = match serde_json::from_str(&raw_text) {
            Ok(v) => redact_json_value(v, &active_tokens),
            Err(_) => {
                return SupervisorRpcResponse {
                    ok: false,
                    result: None,
                    error: Some("protocol_error".to_string()),
                    message: Some(format!(
                        "supervisor returned invalid JSON (HTTP {})",
                        status.as_u16()
                    )),
                };
            }
        };

        if status.is_success() && parsed.get("ok").and_then(Value::as_bool) == Some(true) {
            return SupervisorRpcResponse {
                ok: true,
                result: parsed.get("result").cloned(),
                error: None,
                message: None,
            };
        }

        let err_obj = parsed.get("error").and_then(Value::as_object);
        let code = err_obj
            .and_then(|o| o.get("code"))
            .and_then(Value::as_str)
            .map(str::to_string)
            .or_else(|| {
                if status.as_u16() == 401 {
                    Some("unauthorized".to_string())
                } else {
                    Some("supervisor_error".to_string())
                }
            });
        let msg = err_obj
            .and_then(|o| o.get("message"))
            .and_then(Value::as_str)
            .map(|s| redact_sensitive_text(s, &active_tokens))
            .unwrap_or_else(|| format!("supervisor RPC failed (HTTP {})", status.as_u16()));

        SupervisorRpcResponse {
            ok: false,
            result: None,
            error: code,
            message: Some(msg),
        }
    }

    /// Runs the authenticated WebSocket event loop with automatic reconnect, bounded exponential
    /// backoff, and unconditional full `GET /api/v1/state` resync on connect, `boot_id` change,
    /// `event_seq` gap, or `state_updated` invalidation.
    pub async fn run_ws_loop<FConn, FEvent>(
        &self,
        mut shutdown_rx: watch::Receiver<bool>,
        base_backoff_ms: u64,
        max_backoff_ms: u64,
        mut on_connection: FConn,
        mut on_event: FEvent,
    ) where
        FConn: FnMut(BridgeConnectionState),
        FEvent: FnMut(Value),
    {
        let mut tracker = WsResyncTracker::new();
        let mut attempt: u32 = 0;

        loop {
            if *shutdown_rx.borrow() {
                break;
            }

            let discovery = match self.read_bridge_discovery() {
                Ok(d) => d,
                Err(reason) => {
                    attempt = attempt.saturating_add(1);
                    on_connection(BridgeConnectionState {
                        connected: false,
                        boot_id: tracker.last_boot_id().map(str::to_string),
                        reason: Some(redact_sensitive_text(&reason, &[])),
                        reconnecting: Some(true),
                        attempt: Some(attempt),
                        ts: Some(unix_now_secs()),
                    });
                    if wait_or_shutdown(
                        &mut shutdown_rx,
                        Duration::from_millis(compute_backoff_ms(
                            attempt,
                            base_backoff_ms,
                            max_backoff_ms,
                        )),
                    )
                    .await
                    {
                        break;
                    }
                    continue;
                }
            };

            let active_tokens = [discovery.token.as_str()];
            let ws_url = format!("ws://{}:{}/api/v1/events", discovery.host, discovery.port);
            let mut request = match ws_url.into_client_request() {
                Ok(req) => req,
                Err(_) => {
                    attempt = attempt.saturating_add(1);
                    if wait_or_shutdown(
                        &mut shutdown_rx,
                        Duration::from_millis(compute_backoff_ms(
                            attempt,
                            base_backoff_ms,
                            max_backoff_ms,
                        )),
                    )
                    .await
                    {
                        break;
                    }
                    continue;
                }
            };
            let Ok(bearer_val) = HeaderValue::from_str(&format!("Bearer {}", discovery.token))
            else {
                attempt = attempt.saturating_add(1);
                if wait_or_shutdown(
                    &mut shutdown_rx,
                    Duration::from_millis(compute_backoff_ms(
                        attempt,
                        base_backoff_ms,
                        max_backoff_ms,
                    )),
                )
                .await
                {
                    break;
                }
                continue;
            };
            request.headers_mut().insert(WS_AUTHORIZATION, bearer_val);

            let ws_connect = tokio::select! {
                res = tokio_tungstenite::connect_async(request) => res,
                _ = shutdown_rx.changed() => {
                    if *shutdown_rx.borrow() {
                        break;
                    }
                    continue;
                }
            };

            let (mut ws_stream, _resp) = match ws_connect {
                Ok(pair) => pair,
                Err(err) => {
                    attempt = attempt.saturating_add(1);
                    on_connection(BridgeConnectionState {
                        connected: false,
                        boot_id: tracker.last_boot_id().map(str::to_string),
                        reason: Some(redact_sensitive_text(
                            &format!("ws connect failed: {err}"),
                            &active_tokens,
                        )),
                        reconnecting: Some(true),
                        attempt: Some(attempt),
                        ts: Some(unix_now_secs()),
                    });
                    if wait_or_shutdown(
                        &mut shutdown_rx,
                        Duration::from_millis(compute_backoff_ms(
                            attempt,
                            base_backoff_ms,
                            max_backoff_ms,
                        )),
                    )
                    .await
                    {
                        break;
                    }
                    continue;
                }
            };

            attempt = 0;

            // Unconditional full state resync immediately upon connect / reconnect.
            let mut connected_boot_id = Some(discovery.boot_id.clone());
            if let Ok(snapshot) = self.get_state().await {
                if let (Some(bid), Some(seq)) = (
                    snapshot.get("boot_id").and_then(Value::as_str),
                    snapshot.get("event_seq").and_then(Value::as_u64),
                ) {
                    tracker.apply_snapshot(bid, seq);
                    connected_boot_id = Some(bid.to_string());
                    on_connection(BridgeConnectionState {
                        connected: true,
                        boot_id: connected_boot_id.clone(),
                        reason: Some("connected".to_string()),
                        reconnecting: Some(false),
                        attempt: Some(0),
                        ts: Some(unix_now_secs()),
                    });
                    on_event(json!({
                        "protocol_version": PROTOCOL_VERSION,
                        "boot_id": bid,
                        "event_seq": seq,
                        "type": "state_updated",
                        "ts": unix_now_secs(),
                        "payload": snapshot,
                    }));
                } else {
                    on_connection(BridgeConnectionState {
                        connected: true,
                        boot_id: connected_boot_id.clone(),
                        reason: Some("connected".to_string()),
                        reconnecting: Some(false),
                        attempt: Some(0),
                        ts: Some(unix_now_secs()),
                    });
                }
            } else {
                on_connection(BridgeConnectionState {
                    connected: true,
                    boot_id: connected_boot_id.clone(),
                    reason: Some("connected".to_string()),
                    reconnecting: Some(false),
                    attempt: Some(0),
                    ts: Some(unix_now_secs()),
                });
            }

            let mut disconnect_reason = "stream_closed".to_string();
            loop {
                let next_msg = tokio::select! {
                    msg = ws_stream.next() => msg,
                    _ = shutdown_rx.changed() => {
                        if *shutdown_rx.borrow() {
                            return;
                        }
                        continue;
                    }
                };

                let Some(frame_res) = next_msg else {
                    break;
                };

                let frame = match frame_res {
                    Ok(m) => m,
                    Err(err) => {
                        disconnect_reason =
                            redact_sensitive_text(&format!("ws read error: {err}"), &active_tokens);
                        break;
                    }
                };

                match frame {
                    Message::Text(txt) => {
                        let Ok(raw_env) = serde_json::from_str::<Value>(&txt) else {
                            continue;
                        };
                        let envelope = redact_json_value(raw_env, &active_tokens);
                        let event_type = envelope
                            .get("type")
                            .and_then(Value::as_str)
                            .unwrap_or_default()
                            .to_string();

                        match tracker.evaluate_event(&envelope) {
                            ResyncDecision::IgnoreStale => {}
                            ResyncDecision::AcceptEvent => {
                                on_event(envelope);
                            }
                            ResyncDecision::ResyncRequired {
                                reason: _reason,
                                forward_event,
                            } => {
                                if forward_event {
                                    on_event(envelope);
                                }
                                if let Ok(snapshot) = self.get_state().await {
                                    if let (Some(bid), Some(seq)) = (
                                        snapshot.get("boot_id").and_then(Value::as_str),
                                        snapshot.get("event_seq").and_then(Value::as_u64),
                                    ) {
                                        tracker.apply_snapshot(bid, seq);
                                        on_event(json!({
                                            "protocol_version": PROTOCOL_VERSION,
                                            "boot_id": bid,
                                            "event_seq": seq,
                                            "type": "state_updated",
                                            "ts": unix_now_secs(),
                                            "payload": snapshot,
                                        }));
                                    }
                                }
                            }
                        }

                        if event_type == "shutdown" {
                            disconnect_reason = "server_shutdown".to_string();
                            break;
                        }
                    }
                    Message::Close(_) => {
                        disconnect_reason = "server_closed".to_string();
                        break;
                    }
                    Message::Ping(_) | Message::Pong(_) | Message::Binary(_) | Message::Frame(_) => {}
                }
            }

            attempt = attempt.saturating_add(1);
            on_connection(BridgeConnectionState {
                connected: false,
                boot_id: tracker.last_boot_id().map(str::to_string),
                reason: Some(disconnect_reason),
                reconnecting: Some(true),
                attempt: Some(attempt),
                ts: Some(unix_now_secs()),
            });

            if wait_or_shutdown(
                &mut shutdown_rx,
                Duration::from_millis(compute_backoff_ms(attempt, base_backoff_ms, max_backoff_ms)),
            )
            .await
            {
                break;
            }
        }
    }
}

async fn wait_or_shutdown(shutdown_rx: &mut watch::Receiver<bool>, delay: Duration) -> bool {
    tokio::select! {
        _ = tokio::time::sleep(delay) => *shutdown_rx.borrow(),
        _ = shutdown_rx.changed() => *shutdown_rx.borrow(),
    }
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
    use futures_util::SinkExt;
    use std::sync::{Arc, Mutex};
    use tempfile::tempdir;
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    use tokio::net::TcpListener;
    use tokio_tungstenite::tungstenite::handshake::server::{
        ErrorResponse, Request as WsRequest, Response as WsResponse,
    };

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
        // Debug format must never leak token
        assert!(!format!("{parsed:?}").contains("secret-token-xyz"));

        // Non-loopback host MUST fail closed
        let bad_host = valid.replace("127.0.0.1", "0.0.0.0");
        assert!(parse_bridge_discovery_str(&bad_host).is_err());

        let lan_host = valid.replace("127.0.0.1", "192.168.1.5");
        assert!(parse_bridge_discovery_str(&lan_host).is_err());

        // Wrong protocol_version MUST fail
        let bad_proto = valid.replace("\"protocol_version\": 1", "\"protocol_version\": 2");
        assert!(parse_bridge_discovery_str(&bad_proto).is_err());

        // Invalid port 0 MUST fail
        let bad_port = valid.replace("54321", "0");
        assert!(parse_bridge_discovery_str(&bad_port).is_err());

        // Missing token MUST fail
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

        let missing_pid = r#"{"protocol_version": 1, "host": "127.0.0.1", "port": 5000, "token": "abc"}"#;
        assert!(parse_supervisor_discovery_str(missing_pid).is_err());
    }

    #[test]
    fn ws_resync_tracker_detects_boot_change_seq_gap_stale_and_invalidation() {
        let mut tracker = WsResyncTracker::new();
        tracker.apply_snapshot("boot-A", 10);

        // Stale / duplicate ignored
        let dup = json!({"boot_id": "boot-A", "event_seq": 10, "type": "chat_bubble", "payload": {}});
        assert_eq!(tracker.evaluate_event(&dup), ResyncDecision::IgnoreStale);

        // Contiguous next event accepted
        let next = json!({"boot_id": "boot-A", "event_seq": 11, "type": "chat_bubble", "payload": {}});
        assert_eq!(tracker.evaluate_event(&next), ResyncDecision::AcceptEvent);

        // Sequence gap triggers resync
        let gap = json!({"boot_id": "boot-A", "event_seq": 14, "type": "chat_bubble", "payload": {}});
        assert_eq!(
            tracker.evaluate_event(&gap),
            ResyncDecision::ResyncRequired {
                reason: "event_seq_gap",
                forward_event: true,
            }
        );
        assert!(tracker.needs_resync());

        // Stale / duplicate same-boot event while needs_resync=true MUST still be ignored
        let stale_while_pending =
            json!({"boot_id": "boot-A", "event_seq": 14, "type": "chat_bubble", "payload": {}});
        assert_eq!(
            tracker.evaluate_event(&stale_while_pending),
            ResyncDecision::IgnoreStale
        );
        assert!(tracker.needs_resync());

        let older_while_pending =
            json!({"boot_id": "boot-A", "event_seq": 12, "type": "chat_bubble", "payload": {}});
        assert_eq!(
            tracker.evaluate_event(&older_while_pending),
            ResyncDecision::IgnoreStale
        );
        assert!(tracker.needs_resync());

        // Same-boot snapshot with lower event_seq while needs_resync=true MUST be rejected
        // without moving last_event_seq backwards or clearing needs_resync
        tracker.apply_snapshot("boot-A", 13);
        assert_eq!(tracker.last_event_seq(), Some(14));
        assert!(tracker.needs_resync());

        // If the previous resync failed, the next newer event still retries resync
        let after_failed =
            json!({"boot_id": "boot-A", "event_seq": 15, "type": "chat_bubble", "payload": {}});
        assert_eq!(
            tracker.evaluate_event(&after_failed),
            ResyncDecision::ResyncRequired {
                reason: "pending_resync_retry",
                forward_event: true,
            }
        );
        // Equal or higher snapshot clears needs_resync and resumes contiguous acceptance
        tracker.apply_snapshot("boot-A", 15);
        assert_eq!(tracker.last_event_seq(), Some(15));
        assert!(!tracker.needs_resync());

        // state_updated with invalidated=true triggers resync without forwarding raw invalidation
        let inv = json!({
            "boot_id": "boot-A",
            "event_seq": 16,
            "type": "state_updated",
            "payload": {"invalidated": true}
        });
        assert_eq!(
            tracker.evaluate_event(&inv),
            ResyncDecision::ResyncRequired {
                reason: "state_invalidated",
                forward_event: false,
            }
        );
        tracker.apply_snapshot("boot-A", 16);

        // boot_id change triggers resync
        let reboot = json!({"boot_id": "boot-B", "event_seq": 1, "type": "chat_bubble", "payload": {}});
        assert_eq!(
            tracker.evaluate_event(&reboot),
            ResyncDecision::ResyncRequired {
                reason: "boot_id_changed",
                forward_event: true,
            }
        );
    }

    #[test]
    fn redact_sensitive_text_strips_tokens_keys_cookies_and_paths() {
        let active = "my_super_secret_bridge_token_12345";
        let raw = format!(
            "Error calling http://127.0.0.1:9999 with Authorization: Bearer {active}, key sk-proj1234567890, gemini AIzaSyAbCdEf12345678, file D:\\Desktop\\code\\GeminiChatRobot\\ChatRobot\\runtime\\desktop_bridge.json and /home/user/.env\nCookie: SESSDATA=secret123; bili_jct=xyz"
        );
        let cleaned = redact_sensitive_text(&raw, &[active]);
        assert!(!cleaned.contains(active));
        assert!(!cleaned.contains("sk-proj1234567890"));
        assert!(!cleaned.contains("AIzaSyAbCdEf12345678"));
        assert!(!cleaned.contains("SESSDATA"));
        assert!(!cleaned.contains("GeminiChatRobot"));
        assert!(!cleaned.contains("/home/user/.env"));
        assert!(cleaned.contains("Bearer <redacted>"));
        assert!(cleaned.contains("<path>"));
    }

    #[tokio::test]
    async fn offline_loopback_http_and_ws_proxy_enforces_bearer_and_resyncs() {
        let expected_token = "loopback_test_token_abc123";
        let expected_auth = format!("Bearer {expected_token}");

        let listener = TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind loopback");
        let port = listener.local_addr().expect("local addr").port();

        let state_call_count = Arc::new(Mutex::new(0u32));
        let ws_auth_seen = Arc::new(Mutex::new(false));
        let http_auth_violations = Arc::new(Mutex::new(Vec::<String>::new()));

        let state_call_count_srv = Arc::clone(&state_call_count);
        let ws_auth_seen_srv = Arc::clone(&ws_auth_seen);
        let http_auth_violations_srv = Arc::clone(&http_auth_violations);
        let expected_auth_srv = expected_auth.clone();

        let server_task = tokio::spawn(async move {
            loop {
                let Ok((mut stream, _)) = listener.accept().await else {
                    break;
                };
                let state_counter = Arc::clone(&state_call_count_srv);
                let ws_auth_flag = Arc::clone(&ws_auth_seen_srv);
                let violations = Arc::clone(&http_auth_violations_srv);
                let exp_auth = expected_auth_srv.clone();

                tokio::spawn(async move {
                    let mut peek_buf = [0u8; 256];
                    let Ok(n) = stream.peek(&mut peek_buf).await else {
                        return;
                    };
                    let head = String::from_utf8_lossy(&peek_buf[..n]);
                    if head.starts_with("GET /api/v1/events ") {
                        let exp_auth_ws = exp_auth.clone();
                        let ws_flag = Arc::clone(&ws_auth_flag);
                        let viol_ws = Arc::clone(&violations);
                        let ws_res = tokio_tungstenite::accept_hdr_async(
                            stream,
                            move |req: &WsRequest, resp: WsResponse| -> Result<WsResponse, ErrorResponse> {
                                if req.uri().query().is_some() {
                                    viol_ws.lock().unwrap().push("ws_query_present".to_string());
                                }
                                let auth_ok = req
                                    .headers()
                                    .get("authorization")
                                    .and_then(|v| v.to_str().ok())
                                    == Some(exp_auth_ws.as_str());
                                if auth_ok {
                                    *ws_flag.lock().unwrap() = true;
                                    Ok(resp)
                                } else {
                                    viol_ws.lock().unwrap().push("ws_missing_auth".to_string());
                                    Err(tokio_tungstenite::tungstenite::http::Response::builder()
                                        .status(401)
                                        .body(None)
                                        .unwrap())
                                }
                            },
                        )
                        .await;

                        if let Ok(mut ws) = ws_res {
                            // 1. Contiguous event seq=2 (after initial state seq=1)
                            let ev2 = json!({
                                "protocol_version": 1,
                                "boot_id": "boot-mock-1",
                                "event_seq": 2,
                                "type": "chat_bubble",
                                "ts": 1798790402,
                                "payload": {"message_id": "desktop:msg:2", "text": "hello"}
                            });
                            let _ = ws.send(Message::Text(ev2.to_string())).await;

                            // 2. Duplicate seq=2 (must be ignored)
                            let _ = ws.send(Message::Text(ev2.to_string())).await;

                            // 3. Gap seq=5 (must trigger GET /api/v1/state resync!)
                            let ev5 = json!({
                                "protocol_version": 1,
                                "boot_id": "boot-mock-1",
                                "event_seq": 5,
                                "type": "background_activity",
                                "ts": 1798790405,
                                "payload": {"activity": "thinking"}
                            });
                            let _ = ws.send(Message::Text(ev5.to_string())).await;

                            // 4. boot_id change (must trigger GET /api/v1/state resync!)
                            let ev_reboot = json!({
                                "protocol_version": 1,
                                "boot_id": "boot-mock-2",
                                "event_seq": 1,
                                "type": "chat_bubble",
                                "ts": 1798790406,
                                "payload": {"message_id": "desktop:msg:3", "text": "restarted"}
                            });
                            let _ = ws.send(Message::Text(ev_reboot.to_string())).await;

                            // Keep socket open briefly for test client to consume
                            tokio::time::sleep(Duration::from_millis(250)).await;
                        }
                        return;
                    }

                    // Plain HTTP loopback handler
                    let mut req_buf = vec![0u8; 4096];
                    let Ok(read_n) = stream.read(&mut req_buf).await else {
                        return;
                    };
                    let req_str = String::from_utf8_lossy(&req_buf[..read_n]);
                    let first_line = req_str.lines().next().unwrap_or("");
                    let path = first_line.split_whitespace().nth(1).unwrap_or("");

                    if path.contains("token=") {
                        violations.lock().unwrap().push(format!("query_token:{path}"));
                    }
                    let has_valid_auth = req_str.lines().any(|line| {
                        let lower = line.to_ascii_lowercase();
                        lower.starts_with("authorization:")
                            && line.split_once(':').map(|(_, v)| v.trim()) == Some(exp_auth.as_str())
                    });
                    if !has_valid_auth {
                        violations.lock().unwrap().push(format!("bad_auth:{path}"));
                        let resp = "HTTP/1.1 401 Unauthorized\r\nContent-Type: application/json\r\nContent-Length: 27\r\nConnection: close\r\n\r\n{\"ok\":false,\"error\":\"auth\"}";
                        let _ = stream.write_all(resp.as_bytes()).await;
                        return;
                    }

                    let body_json = if path == "/api/v1/health" {
                        json!({"ok": true, "protocol_version": 1, "boot_id": "boot-mock-1", "event_seq": 1})
                    } else if path == "/api/v1/state" {
                        let mut c = state_counter.lock().unwrap();
                        *c += 1;
                        let count = *c;
                        let (bid, seq) = match count {
                            1 => ("boot-mock-1", 1),
                            2 => ("boot-mock-1", 5),
                            _ => ("boot-mock-2", 1),
                        };
                        json!({
                            "protocol_version": 1,
                            "boot_id": bid,
                            "event_seq": seq,
                            "activity_mode": "活跃",
                            "micro_state": {"pose_hint": "idle", "mood_flavor": "neutral", "energy_band": "high", "is_sleeping": false, "is_awake_recently": false, "pending_approval_count": 0, "background_glint": "none"},
                            "background_glint": "none",
                            "pending_approval_count": 0,
                            "updated_at": 1798790400
                        })
                    } else if path == "/rpc" {
                        json!({
                            "ok": true,
                            "result": {"state": "RUNNING", "pid": 9999}
                        })
                    } else {
                        json!({"ok": false, "error": "not_found"})
                    };

                    let body_str = body_json.to_string();
                    let resp = format!(
                        "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                        body_str.len(),
                        body_str
                    );
                    let _ = stream.write_all(resp.as_bytes()).await;
                });
            }
        });

        let dir = tempdir().expect("tempdir");
        let bridge_file = dir.path().join("desktop_bridge.json");
        let sup_file = dir.path().join("supervisor_ipc.json");
        fs::write(
            &bridge_file,
            json!({
                "protocol_version": 1,
                "boot_id": "boot-mock-1",
                "pid": 1234,
                "host": "127.0.0.1",
                "port": port,
                "token": expected_token,
                "started_at": 1798790400
            })
            .to_string(),
        )
        .expect("write bridge discovery");
        fs::write(
            &sup_file,
            json!({
                "protocol_version": 1,
                "pid": 1234,
                "host": "127.0.0.1",
                "port": port,
                "token": expected_token
            })
            .to_string(),
        )
        .expect("write supervisor discovery");

        let proxy = BridgeProxy::new(bridge_file, sup_file);

        // 1. Verify authenticated HTTP endpoints
        let health = proxy.get_health().await.expect("health ok");
        assert_eq!(health.get("ok").and_then(Value::as_bool), Some(true));

        let sup_res = proxy.supervisor_rpc("status", json!({})).await;
        assert!(sup_res.ok);
        assert_eq!(
            sup_res
                .result
                .as_ref()
                .and_then(|r| r.get("state"))
                .and_then(Value::as_str),
            Some("RUNNING")
        );

        // 2. Verify authenticated WS loop + resync on connect, seq gap, and boot_id change
        let (shutdown_tx, shutdown_rx) = watch::channel(false);
        let conn_events = Arc::new(Mutex::new(Vec::<BridgeConnectionState>::new()));
        let ws_events = Arc::new(Mutex::new(Vec::<Value>::new()));
        let conn_clone = Arc::clone(&conn_events);
        let ev_clone = Arc::clone(&ws_events);
        let proxy_ws = proxy.clone();

        let ws_task = tokio::spawn(async move {
            proxy_ws
                .run_ws_loop(
                    shutdown_rx,
                    20,
                    50,
                    move |c| conn_clone.lock().unwrap().push(c),
                    move |e| ev_clone.lock().unwrap().push(e),
                )
                .await;
        });

        // Wait until all 3 state pulls (connect + seq gap + boot_id change) complete
        for _ in 0..40 {
            if *state_call_count.lock().unwrap() >= 3 {
                break;
            }
            tokio::time::sleep(Duration::from_millis(25)).await;
        }
        let _ = shutdown_tx.send(true);
        let _ = ws_task.await;
        server_task.abort();

        assert!(*ws_auth_seen.lock().unwrap(), "WS must send Bearer header");
        assert!(
            http_auth_violations.lock().unwrap().is_empty(),
            "zero auth or query-token violations allowed: {:?}",
            http_auth_violations.lock().unwrap()
        );
        assert!(
            *state_call_count.lock().unwrap() >= 3,
            "expected >= 3 GET /api/v1/state resyncs (connect, seq gap, boot_id change), got {}",
            *state_call_count.lock().unwrap()
        );

        let received_events = ws_events.lock().unwrap();
        let chat_seq2_count = received_events
            .iter()
            .filter(|e| {
                e.get("type").and_then(Value::as_str) == Some("chat_bubble")
                    && e.get("event_seq").and_then(Value::as_u64) == Some(2)
            })
            .count();
        assert_eq!(chat_seq2_count, 1, "duplicate event_seq=2 must be ignored");

        let received_conns = conn_events.lock().unwrap();
        assert!(received_conns.iter().any(|c| c.connected));
    }
}
