use super::discovery::{
    parse_bridge_discovery_str, parse_supervisor_discovery_str, resolve_chatrobot_runtime_dir,
    BridgeDiscovery, SupervisorDiscovery, SupervisorRpcResponse, PROTOCOL_VERSION,
};
use super::redaction::{redact_json_value, redact_sensitive_text};
use reqwest::header::{AUTHORIZATION, CONTENT_TYPE};
use serde_json::{json, Value};
use std::fs;
use std::path::PathBuf;
use std::time::Duration;

pub const MAX_CHAT_TEXT_CHARS: usize = 2000;
pub const MAX_FOOD_NAME_CHARS: usize = 64;

const DEFAULT_HTTP_TIMEOUT_SECS: u64 = 8;
const CHAT_HTTP_TIMEOUT_SECS: u64 = 65;
const SUPERVISOR_HTTP_TIMEOUT_SECS: u64 = 6;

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

        let resp = req.send().await.map_err(|err| {
            redact_sensitive_text(&format!("bridge request failed: {err}"), &active_tokens)
        })?;

        let status = resp.status();
        let text = resp.text().await.map_err(|err| {
            redact_sensitive_text(&format!("bridge read failed: {err}"), &active_tokens)
        })?;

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

    pub async fn get_turn_traces(&self, limit: u32) -> Result<Value, String> {
        let safe_limit = limit.clamp(1, 200);
        self.bridge_request(
            reqwest::Method::GET,
            &format!("/api/v1/trace/recent?limit={safe_limit}"),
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
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::bridge_proxy::discovery::BridgeConnectionState;
    use futures_util::SinkExt;
    use std::sync::{Arc, Mutex};
    use tempfile::tempdir;
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    use tokio::net::TcpListener;
    use tokio::sync::watch;
    use tokio_tungstenite::tungstenite::handshake::server::{
        ErrorResponse, Request as WsRequest, Response as WsResponse,
    };
    use tokio_tungstenite::tungstenite::Message;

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
                            move |req: &WsRequest,
                                  resp: WsResponse|
                                  -> Result<WsResponse, ErrorResponse> {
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
                            let ev2 = json!({
                                "protocol_version": 1,
                                "boot_id": "boot-mock-1",
                                "event_seq": 2,
                                "type": "chat_bubble",
                                "ts": 1798790402,
                                "payload": {"message_id": "desktop:msg:2", "text": "hello"}
                            });
                            let _ = ws.send(Message::Text(ev2.to_string())).await;
                            let _ = ws.send(Message::Text(ev2.to_string())).await;

                            let ev5 = json!({
                                "protocol_version": 1,
                                "boot_id": "boot-mock-1",
                                "event_seq": 5,
                                "type": "background_activity",
                                "ts": 1798790405,
                                "payload": {"activity": "thinking"}
                            });
                            let _ = ws.send(Message::Text(ev5.to_string())).await;

                            let ev_reboot = json!({
                                "protocol_version": 1,
                                "boot_id": "boot-mock-2",
                                "event_seq": 1,
                                "type": "chat_bubble",
                                "ts": 1798790406,
                                "payload": {"message_id": "desktop:msg:3", "text": "restarted"}
                            });
                            let _ = ws.send(Message::Text(ev_reboot.to_string())).await;

                            tokio::time::sleep(Duration::from_millis(250)).await;
                        }
                        return;
                    }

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
                    } else if path.starts_with("/api/v1/trace/recent") {
                        json!({
                            "enabled": true,
                            "items": [
                                {
                                    "trace_id": "abc123def456",
                                    "boot_id": "boot-mock-1",
                                    "seq": 1,
                                    "session_kind": "owner_private",
                                    "send_outcome": "SENT",
                                    "total_ms": 42.5
                                }
                            ],
                            "requested_path": path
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

        let health = proxy.get_health().await.expect("health ok");
        assert_eq!(health.get("ok").and_then(Value::as_bool), Some(true));

        let traces = proxy.get_turn_traces(999).await.expect("traces ok");
        assert_eq!(traces.get("enabled").and_then(Value::as_bool), Some(true));
        assert_eq!(
            traces.get("requested_path").and_then(Value::as_str),
            Some("/api/v1/trace/recent?limit=200")
        );
        assert_eq!(
            traces
                .get("items")
                .and_then(Value::as_array)
                .map(|a| a.len()),
            Some(1)
        );
        let traces_min = proxy.get_turn_traces(0).await.expect("traces min ok");
        assert_eq!(
            traces_min.get("requested_path").and_then(Value::as_str),
            Some("/api/v1/trace/recent?limit=1")
        );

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
