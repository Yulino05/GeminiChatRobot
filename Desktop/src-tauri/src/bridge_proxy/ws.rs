use super::client::BridgeProxy;
use super::discovery::{BridgeConnectionState, PROTOCOL_VERSION};
use super::redaction::{redact_json_value, redact_sensitive_text};
use futures_util::StreamExt;
use serde_json::{json, Value};
use std::time::{Duration, SystemTime, UNIX_EPOCH};
use tokio::sync::watch;
use tokio_tungstenite::tungstenite::client::IntoClientRequest;
use tokio_tungstenite::tungstenite::http::header::{
    HeaderValue, AUTHORIZATION as WS_AUTHORIZATION,
};
use tokio_tungstenite::tungstenite::Message;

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

async fn wait_or_shutdown(shutdown_rx: &mut watch::Receiver<bool>, delay: Duration) -> bool {
    tokio::select! {
        _ = tokio::time::sleep(delay) => *shutdown_rx.borrow(),
        _ = shutdown_rx.changed() => *shutdown_rx.borrow(),
    }
}

impl BridgeProxy {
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
                        disconnect_reason = redact_sensitive_text(
                            &format!("ws read error: {err}"),
                            &active_tokens,
                        );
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
                    Message::Ping(_)
                    | Message::Pong(_)
                    | Message::Binary(_)
                    | Message::Frame(_) => {}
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
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ws_resync_tracker_detects_boot_change_seq_gap_stale_and_invalidation() {
        let mut tracker = WsResyncTracker::new();
        tracker.apply_snapshot("boot-A", 10);

        let dup =
            json!({"boot_id": "boot-A", "event_seq": 10, "type": "chat_bubble", "payload": {}});
        assert_eq!(tracker.evaluate_event(&dup), ResyncDecision::IgnoreStale);

        let next =
            json!({"boot_id": "boot-A", "event_seq": 11, "type": "chat_bubble", "payload": {}});
        assert_eq!(tracker.evaluate_event(&next), ResyncDecision::AcceptEvent);

        let traced = json!({
            "boot_id": "boot-A",
            "event_seq": 12,
            "type": "turn_traced",
            "payload": {
                "trace_id": "tr001",
                "session_kind": "owner_private",
                "send_outcome": "SENT",
                "total_ms": 38.2
            }
        });
        assert_eq!(tracker.evaluate_event(&traced), ResyncDecision::AcceptEvent);

        let gap =
            json!({"boot_id": "boot-A", "event_seq": 15, "type": "chat_bubble", "payload": {}});
        assert_eq!(
            tracker.evaluate_event(&gap),
            ResyncDecision::ResyncRequired {
                reason: "event_seq_gap",
                forward_event: true,
            }
        );
        assert!(tracker.needs_resync());

        let stale_while_pending =
            json!({"boot_id": "boot-A", "event_seq": 15, "type": "chat_bubble", "payload": {}});
        assert_eq!(
            tracker.evaluate_event(&stale_while_pending),
            ResyncDecision::IgnoreStale
        );
        assert!(tracker.needs_resync());

        let older_while_pending =
            json!({"boot_id": "boot-A", "event_seq": 13, "type": "chat_bubble", "payload": {}});
        assert_eq!(
            tracker.evaluate_event(&older_while_pending),
            ResyncDecision::IgnoreStale
        );
        assert!(tracker.needs_resync());

        tracker.apply_snapshot("boot-A", 14);
        assert_eq!(tracker.last_event_seq(), Some(15));
        assert!(tracker.needs_resync());

        let after_failed =
            json!({"boot_id": "boot-A", "event_seq": 16, "type": "chat_bubble", "payload": {}});
        assert_eq!(
            tracker.evaluate_event(&after_failed),
            ResyncDecision::ResyncRequired {
                reason: "pending_resync_retry",
                forward_event: true,
            }
        );
        tracker.apply_snapshot("boot-A", 16);
        assert_eq!(tracker.last_event_seq(), Some(16));
        assert!(!tracker.needs_resync());

        let inv = json!({
            "boot_id": "boot-A",
            "event_seq": 17,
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
        tracker.apply_snapshot("boot-A", 17);

        let reboot =
            json!({"boot_id": "boot-B", "event_seq": 1, "type": "chat_bubble", "payload": {}});
        assert_eq!(
            tracker.evaluate_event(&reboot),
            ResyncDecision::ResyncRequired {
                reason: "boot_id_changed",
                forward_event: true,
            }
        );
    }
}
