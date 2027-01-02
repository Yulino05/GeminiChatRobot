import type { AssetPackManifest } from "./manifest";

export const DESKTOP_PROTOCOL_VERSION = 1 as const;
export const DESKTOP_MAX_CHAT_TEXT_CHARS = 2000 as const;
export const DESKTOP_MAX_FOOD_NAME_CHARS = 64 as const;

export const DESKTOP_VALID_ACTIVITY_MODES = ["活跃", "摸鱼", "犯困", "休眠"] as const;
export type ActivityMode = (typeof DESKTOP_VALID_ACTIVITY_MODES)[number];

export const DESKTOP_VALID_AFFECT_FLAVORS = [
  "joy_smug",
  "warm_cozy",
  "flustered",
  "excited",
  "hurt_chain",
  "angry",
  "worried",
  "down_guilty",
] as const;
export type AffectFlavorId = (typeof DESKTOP_VALID_AFFECT_FLAVORS)[number];

export type AffectPolarity = "neutral" | "positive" | "negative" | "mixed";
export type AffectTargetScope = "owner" | "external";
export type EnergyBand = "high" | "normal" | "low" | "sleeping";

export const DESKTOP_VALID_BACKGROUND_GLINTS = [
  "none",
  "thinking",
  "tool",
  "note",
  "coding",
  "result",
  "approval",
] as const;
export type BackgroundGlint = (typeof DESKTOP_VALID_BACKGROUND_GLINTS)[number];

export const DESKTOP_VALID_TOUCH_ZONES = ["head", "cheek", "body"] as const;
export type TouchZone = (typeof DESKTOP_VALID_TOUCH_ZONES)[number];

export const DESKTOP_VALID_TOUCH_GESTURES = ["tap", "double_tap", "stroke"] as const;
export type TouchGesture = (typeof DESKTOP_VALID_TOUCH_GESTURES)[number];

export type MemorySourceKind =
  | "user_explicit"
  | "inferred"
  | "summary"
  | "external_media";
export type MemoryConflictStatus = "none" | "potential_conflict" | "superseded";
export type DoctorCheckStatus = "PASS" | "WARN" | "FAIL" | "SKIPPED";

export interface DesktopLevels {
  energy: number;
  satiety: number;
  mood: number;
  mood_fast: number;
  mood_slow: number;
  social_battery: number;
  [key: string]: number;
}

export interface DesktopMicroState {
  pose_hint: string;
  mood_flavor: AffectFlavorId | "neutral";
  energy_band: EnergyBand;
  is_sleeping: boolean;
  is_awake_recently: boolean;
  pending_approval_count: number;
  background_glint: BackgroundGlint;
}

export interface DesktopAffectItemView {
  flavor_id: AffectFlavorId;
  label_zh: string;
  polarity: AffectPolarity;
  target_scope: AffectTargetScope;
  stage: string;
  remaining_seconds: number;
  intensity?: number;
}

export interface DesktopAffectView {
  enabled: boolean;
  has_active: boolean;
  dominant_polarity: AffectPolarity;
  is_moderate_negative: boolean;
  active_items: DesktopAffectItemView[];
  last_turn_closed_cleanly: boolean;
  offline_gap_detected: boolean;
}

export interface DesktopWakeStateView {
  local_ready?: boolean;
  wake_generation?: number;
  offline_gap_detected?: boolean;
  is_awake_recently?: boolean;
  wake_hint?: string;
  last_sleep_cause?: string;
  last_sleep_duration_sec?: number;
  [key: string]: unknown;
}

export interface DesktopTokenBudgetView {
  enabled?: boolean;
  used_tokens?: number;
  reserved_tokens?: number;
  daily_limit?: number;
  owner_reserve?: number;
  remaining_tokens?: number;
  utilization_ratio?: number;
  [key: string]: unknown;
}

export interface DesktopProviderHealthView {
  primary_provider?: string;
  fallback_provider?: string;
  active_provider?: string;
  healthy?: boolean;
  any_circuit_open?: boolean;
  circuits?: unknown[];
  total_llm_errors?: number;
  last_error_category?: string;
  [key: string]: unknown;
}

export interface DesktopStateSnapshot {
  protocol_version: 1;
  boot_id: string;
  event_seq: number;
  activity_mode: ActivityMode | string;
  levels: DesktopLevels;
  affect: DesktopAffectView;
  wake_state: DesktopWakeStateView;
  dashboard: Record<string, unknown>;
  token_budget: DesktopTokenBudgetView;
  provider_health: DesktopProviderHealthView;
  pending_approval_count: number;
  micro_state: DesktopMicroState;
  background_glint: BackgroundGlint;
  updated_at: number;
}

export interface DesktopHealthResponse {
  ok: boolean;
  protocol_version: 1;
  boot_id: string;
  event_seq: number;
}

export type DesktopEventType =
  | "state_updated"
  | "chat_bubble"
  | "chat_reply"
  | "affect_changed"
  | "pending_memory_changed"
  | "background_activity"
  | "turn_traced"
  | "shutdown";

export interface DesktopEventEnvelope<
  TPayload extends Record<string, unknown> = Record<string, unknown>,
> {
  protocol_version: 1;
  boot_id: string;
  event_seq: number;
  type: DesktopEventType | string;
  ts: number;
  payload: TPayload;
}

export interface DesktopChatSendRequest {
  text: string;
}

export interface DesktopChatSendResponse {
  ok: boolean;
  send_status: "sent" | "failed" | "unconfirmed" | string;
  reply_text: string;
  bubbles: string[];
  message_ids: string[];
  session_id: string;
  protocol_version: 1;
  boot_id: string;
  event_seq: number;
}

export interface DesktopFeedRequest {
  food_name?: string | null;
}

export interface DesktopFeedResult {
  accepted: boolean;
  rejected_reason: string;
  food_name: string;
  satiety_before: number;
  satiety_after: number;
  mood_before: number;
  mood_after: number;
  applied_mood_delta: number;
  satiety_label: string;
  action_hint: string;
}

export interface DesktopTouchEvent {
  zone: TouchZone;
  gesture: TouchGesture;
  client_ts?: number;
}

export interface DesktopTouchResponse {
  accepted: boolean;
  reason: string;
  zone: TouchZone;
  gesture: TouchGesture;
  cooldown_seconds: number;
  cooldown_remaining_seconds: number;
  affect_updated: boolean;
  pose_hint: string;
}

export interface DesktopMemoryCandidateView {
  candidate_id: number;
  category: string;
  summary: string;
  source_kind: MemorySourceKind;
  confidence: number;
  conflict_status: MemoryConflictStatus;
  conflict_target_ids: number[];
  evidence_count: number;
  created_at: number;
  expires_at: number | null;
}

export interface DesktopPendingMemoriesResponse {
  items: DesktopMemoryCandidateView[];
  count: number;
}

export interface DesktopMemoryDecisionResponse {
  ok: boolean;
  action: "approve" | "reject";
  candidate_id: number;
  result: string;
  deep_memory_id?: number;
  tombstone_written?: boolean;
}

export interface DesktopDoctorCheckView {
  name: string;
  status: DoctorCheckStatus;
  error_category: string;
  advice: string;
}

export interface DesktopDoctorSummary {
  schema_version: 1;
  mode: "offline" | "live";
  summary: {
    pass: number;
    warn: number;
    fail: number;
    skipped: number;
  };
  checks: DesktopDoctorCheckView[];
  checked_at: number;
  exit_code: 0 | 1;
}

export type TurnTraceSessionKind =
  | "owner_private"
  | "private"
  | "group"
  | "public_feed"
  | "public_thread"
  | "desktop"
  | string;

export type TurnTraceSendOutcome =
  | "SENT"
  | "FAILED"
  | "UNCONFIRMED"
  | "PASS"
  | "SKIPPED"
  | string;

export interface TurnTraceSourceEntry {
  injected: boolean;
  count: number;
  chars: number;
  ids?: number[];
}

export interface TurnTraceAffectEntry {
  label: string;
  intensity: number;
}

export interface TurnTraceToolCallEntry {
  tool: string;
  decision: string;
}

export interface TurnTraceItem {
  trace_id: string;
  boot_id: string;
  seq: number;
  started_at: number;
  session_kind: TurnTraceSessionKind;
  platform: string;
  scope_ref: string;
  is_direct: boolean;
  is_followup: boolean;
  burst_count: number;
  has_images: boolean;
  trigger_kind: string;
  perceive_ms: number;
  cognition_ms: number;
  plan_ms: number;
  model_ms: number;
  delivery_ms: number;
  total_ms: number;
  sources: Record<string, TurnTraceSourceEntry>;
  dedup_removed: number;
  skill_name: string;
  web_search_reason: string;
  top_affects: TurnTraceAffectEntry[];
  affect_cue_id: string;
  activity_mode: string;
  mood_fast: number;
  mood_slow: number;
  energy: number;
  thinking_level: string;
  max_bubbles: number;
  length_budget: string;
  allow_pass: boolean;
  dynamic_tail_chars: number;
  within_cap: boolean;
  fixed_prefix_sha12: string;
  provider_slot: string;
  route_name: string;
  fallback_used: boolean;
  tokens_in: number;
  tokens_out: number;
  tool_calls: TurnTraceToolCallEntry[];
  structured_failure: string;
  send_outcome: TurnTraceSendOutcome;
  bubbles: number;
  sticker_sent: boolean;
  is_public_channel: boolean;
  privacy_check_ok: boolean;
  gate2_stripped: number;
}

export interface TurnTraceRecentResponse {
  enabled: boolean;
  items: TurnTraceItem[];
}

export interface TurnTraceWsSummary {
  trace_id: string;
  session_kind: TurnTraceSessionKind;
  send_outcome: TurnTraceSendOutcome;
  total_ms: number;
}

export interface BridgeConnectionState {
  connected: boolean;
  boot_id?: string | null;
  reason?: string;
  reconnecting?: boolean;
  attempt?: number;
  ts?: number;
}

export type EdgeDockSide = "left" | "right";
export type ThemeMode = "system" | "light" | "dark";
export type PopoverTab = "chat" | "feed" | "menu";
export type PanelTab =
  | "interact"
  | "overview"
  | "models"
  | "memory"
  | "config"
  | "logs"
  | "settings";

export interface DesktopPrefs {
  x: number;
  y: number;
  scale: number;
  docked: boolean;
  dock_side: EdgeDockSide;
  muted: boolean;
  stealth_hotkey: string;
  auto_pause_fullscreen: boolean;
  dnd_enabled: boolean;
  pack_id: string;
  theme_mode: ThemeMode;
  night_dim_enabled: boolean;
}

export interface PowerGuardState {
  fullscreen_active: boolean;
  dnd_enabled: boolean;
  stealth_active: boolean;
  webview_reloaded?: boolean;
  idle_input_hook_enabled: boolean;
}

export interface AssetPackBundle {
  pack_id: string;
  manifest: AssetPackManifest;
  asset_base_url: string;
  is_fallback_static: boolean;
  available_packs?: string[];
}

export interface PopoverOpenPayload {
  tab?: PopoverTab;
  anchor_x?: number;
  anchor_y?: number;
}

export interface SupervisorRpcResponse<T = Record<string, unknown>> {
  ok: boolean;
  result?: T;
  error?: string;
  message?: string;
}

export function createDefaultDesktopPrefs(): DesktopPrefs {
  return {
    x: 960,
    y: 420,
    scale: 1.0,
    docked: false,
    dock_side: "right",
    muted: false,
    stealth_hotkey: "Ctrl+Shift+H",
    auto_pause_fullscreen: true,
    dnd_enabled: false,
    pack_id: "catgirl_default",
    theme_mode: "system",
    night_dim_enabled: true,
  };
}

export function createDefaultPowerGuardState(): PowerGuardState {
  return {
    fullscreen_active: false,
    dnd_enabled: false,
    stealth_active: false,
    webview_reloaded: false,
    idle_input_hook_enabled: false,
  };
}
