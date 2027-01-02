import {
  DESKTOP_MAX_CHAT_TEXT_CHARS,
  DESKTOP_MAX_FOOD_NAME_CHARS,
  DESKTOP_PROTOCOL_VERSION,
  createDefaultDesktopPrefs,
  createDefaultPowerGuardState,
  createFallbackStaticManifest,
  parseAndValidateManifest,
  type AssetPackBundle,
  type BridgeConnectionState,
  type DesktopChatSendResponse,
  type DesktopDoctorSummary,
  type DesktopEventEnvelope,
  type DesktopFeedResult,
  type DesktopHealthResponse,
  type DesktopMemoryDecisionResponse,
  type DesktopPendingMemoriesResponse,
  type DesktopPrefs,
  type DesktopStateSnapshot,
  type DesktopTouchEvent,
  type DesktopTouchResponse,
  type EdgeDockSide,
  type PanelTab,
  type PopoverOpenPayload,
  type PowerGuardState,
  type SupervisorRpcResponse,
  type TurnTraceRecentResponse,
} from "../types";

export const TAURI_COMMANDS = {
  BRIDGE_GET_HEALTH: "bridge_get_health",
  BRIDGE_GET_STATE: "bridge_get_state",
  BRIDGE_SEND_CHAT: "bridge_send_chat",
  BRIDGE_FEED_PET: "bridge_feed_pet",
  BRIDGE_SEND_TOUCH: "bridge_send_touch",
  BRIDGE_LIST_PENDING_MEMORIES: "bridge_list_pending_memories",
  BRIDGE_APPROVE_MEMORY: "bridge_approve_memory",
  BRIDGE_REJECT_MEMORY: "bridge_reject_memory",
  BRIDGE_GET_DOCTOR_SUMMARY: "bridge_get_doctor_summary",
  BRIDGE_GET_TURN_TRACES: "bridge_get_turn_traces",
  SUPERVISOR_RPC: "supervisor_rpc",
  WINDOW_SET_CLICK_THROUGH: "window_set_click_through",
  WINDOW_START_DRAG: "window_start_drag",
  WINDOW_SET_POSITION: "window_set_position",
  WINDOW_TOGGLE_EDGE_DOCK: "window_toggle_edge_dock",
  WINDOW_OPEN_POPOVER: "window_open_popover",
  WINDOW_CLOSE_POPOVER: "window_close_popover",
  WINDOW_OPEN_PANEL: "window_open_panel",
  WINDOW_TOGGLE_STEALTH: "window_toggle_stealth",
  PREFS_LOAD: "prefs_load",
  PREFS_SAVE: "prefs_save",
  ASSET_READ_PACK_MANIFEST: "asset_read_pack_manifest",
  POWER_GET_GUARD_STATE: "power_get_guard_state",
} as const;

export type TauriCommandName =
  (typeof TAURI_COMMANDS)[keyof typeof TAURI_COMMANDS];

export const TAURI_EVENTS = {
  BRIDGE_EVENT: "desktop://bridge-event",
  BRIDGE_CONNECTION: "desktop://bridge-connection",
  POWER_STATE: "desktop://power-state",
  PREFS_CHANGED: "desktop://prefs-changed",
  POPOVER_OPEN: "desktop://popover-open",
} as const;

export type TauriEventName = (typeof TAURI_EVENTS)[keyof typeof TAURI_EVENTS];

export type UnlistenFn = () => void;

export interface IpcTransport {
  invoke<T>(
    command: TauriCommandName,
    args?: Record<string, unknown>,
  ): Promise<T>;
  listen<T>(
    event: TauriEventName,
    handler: (payload: T) => void,
  ): Promise<UnlistenFn>;
}

export function isTauriRuntimeAvailable(): boolean {
  if (typeof window === "undefined") {
    return false;
  }
  const win = window as unknown as Record<string, unknown>;
  return "__TAURI_INTERNALS__" in win || "__TAURI__" in win;
}

export function createOfflineMockSnapshot(
  overrides: Partial<DesktopStateSnapshot> = {},
): DesktopStateSnapshot {
  const nowSec = Math.floor(Date.now() / 1000);
  return {
    protocol_version: DESKTOP_PROTOCOL_VERSION,
    boot_id: "offline-preview-boot",
    event_seq: 0,
    activity_mode: "活跃",
    levels: {
      energy: 82,
      satiety: 72,
      mood: 66,
      mood_fast: 4,
      mood_slow: 64,
      social_battery: 80,
    },
    affect: {
      enabled: true,
      has_active: false,
      dominant_polarity: "neutral",
      is_moderate_negative: false,
      active_items: [],
      last_turn_closed_cleanly: true,
      offline_gap_detected: false,
    },
    wake_state: {
      local_ready: true,
      wake_generation: 0,
      offline_gap_detected: false,
      is_awake_recently: false,
      wake_hint: "",
    },
    dashboard: {},
    token_budget: {
      enabled: true,
      used_tokens: 0,
      daily_limit: 200000,
      remaining_tokens: 200000,
      utilization_ratio: 0,
    },
    provider_health: {
      healthy: true,
      any_circuit_open: false,
      circuits: [],
      total_llm_errors: 0,
      last_error_category: "",
    },
    pending_approval_count: 0,
    micro_state: {
      pose_hint: "idle",
      mood_flavor: "neutral",
      energy_band: "high",
      is_sleeping: false,
      is_awake_recently: false,
      pending_approval_count: 0,
      background_glint: "none",
    },
    background_glint: "none",
    updated_at: nowSec,
    ...overrides,
  };
}

export class OfflineMockTransport implements IpcTransport {
  private prefs: DesktopPrefs = createDefaultDesktopPrefs();
  private powerState: PowerGuardState = createDefaultPowerGuardState();
  private snapshot: DesktopStateSnapshot = createOfflineMockSnapshot();
  private readonly listeners = new Map<
    TauriEventName,
    Set<(payload: unknown) => void>
  >();

  emit<T>(event: TauriEventName, payload: T): void {
    const handlers = this.listeners.get(event);
    if (!handlers) {
      return;
    }
    for (const handler of [...handlers]) {
      handler(payload);
    }
  }

  async listen<T>(
    event: TauriEventName,
    handler: (payload: T) => void,
  ): Promise<UnlistenFn> {
    let set = this.listeners.get(event);
    if (!set) {
      set = new Set();
      this.listeners.set(event, set);
    }
    const wrapped = handler as (payload: unknown) => void;
    set.add(wrapped);
    return () => {
      set?.delete(wrapped);
    };
  }

  async invoke<T>(
    command: TauriCommandName,
    args: Record<string, unknown> = {},
  ): Promise<T> {
    switch (command) {
      case TAURI_COMMANDS.BRIDGE_GET_HEALTH: {
        const res: DesktopHealthResponse = {
          ok: true,
          protocol_version: DESKTOP_PROTOCOL_VERSION,
          boot_id: this.snapshot.boot_id,
          event_seq: this.snapshot.event_seq,
        };
        return res as unknown as T;
      }
      case TAURI_COMMANDS.BRIDGE_GET_STATE:
        return { ...this.snapshot } as unknown as T;
      case TAURI_COMMANDS.BRIDGE_SEND_CHAT: {
        const text = String(args.text ?? "").trim();
        this.snapshot = {
          ...this.snapshot,
          event_seq: this.snapshot.event_seq + 1,
        };
        const reply = text
          ? `（离线预览模式）收到啦：${text.slice(0, 60)}`
          : "（离线预览模式）我在听哦~";
        const res: DesktopChatSendResponse = {
          ok: true,
          send_status: "sent",
          reply_text: reply,
          bubbles: [reply],
          message_ids: [`offline:msg:${this.snapshot.event_seq}`],
          session_id: "desktop:dm:owner",
          protocol_version: DESKTOP_PROTOCOL_VERSION,
          boot_id: this.snapshot.boot_id,
          event_seq: this.snapshot.event_seq,
        };
        return res as unknown as T;
      }
      case TAURI_COMMANDS.BRIDGE_FEED_PET: {
        const foodName = String(args.food_name ?? "").trim() || "小鱼干";
        const before = this.snapshot.levels.satiety;
        const accepted = before < 95;
        const after = accepted ? Math.min(100, before + 18) : before;
        this.snapshot = {
          ...this.snapshot,
          levels: { ...this.snapshot.levels, satiety: after },
        };
        const res: DesktopFeedResult = {
          accepted,
          rejected_reason: accepted ? "" : "stuffed",
          food_name: foodName,
          satiety_before: before,
          satiety_after: after,
          mood_before: this.snapshot.levels.mood,
          mood_after: accepted
            ? Math.min(100, this.snapshot.levels.mood + 2)
            : this.snapshot.levels.mood,
          applied_mood_delta: accepted ? 2 : 0,
          satiety_label: accepted ? "吃饱啦" : "吃撑啦",
          action_hint: "eat_snack",
        };
        return res as unknown as T;
      }
      case TAURI_COMMANDS.BRIDGE_SEND_TOUCH: {
        const zone = (args.zone as DesktopTouchEvent["zone"]) ?? "head";
        const gesture = (args.gesture as DesktopTouchEvent["gesture"]) ?? "tap";
        const res: DesktopTouchResponse = {
          accepted: true,
          reason: "",
          zone,
          gesture,
          cooldown_seconds: 20,
          cooldown_remaining_seconds: 0,
          affect_updated: true,
          pose_hint: gesture === "stroke" ? "click_shy" : "click_wave",
        };
        return res as unknown as T;
      }
      case TAURI_COMMANDS.BRIDGE_LIST_PENDING_MEMORIES: {
        const res: DesktopPendingMemoriesResponse = { items: [], count: 0 };
        return res as unknown as T;
      }
      case TAURI_COMMANDS.BRIDGE_APPROVE_MEMORY: {
        const cid = Number(args.candidate_id ?? 0);
        const res: DesktopMemoryDecisionResponse = {
          ok: true,
          action: "approve",
          candidate_id: cid,
          result: "approved",
        };
        return res as unknown as T;
      }
      case TAURI_COMMANDS.BRIDGE_REJECT_MEMORY: {
        const cid = Number(args.candidate_id ?? 0);
        const res: DesktopMemoryDecisionResponse = {
          ok: true,
          action: "reject",
          candidate_id: cid,
          result: "rejected",
          tombstone_written: true,
        };
        return res as unknown as T;
      }
      case TAURI_COMMANDS.BRIDGE_GET_DOCTOR_SUMMARY: {
        const res: DesktopDoctorSummary = {
          schema_version: 1,
          mode: "offline",
          summary: { pass: 1, warn: 0, fail: 0, skipped: 0 },
          checks: [
            {
              name: "offline_preview",
              status: "PASS",
              error_category: "",
              advice: "",
            },
          ],
          checked_at: Math.floor(Date.now() / 1000),
          exit_code: 0,
        };
        return res as unknown as T;
      }
      case TAURI_COMMANDS.BRIDGE_GET_TURN_TRACES: {
        const res: TurnTraceRecentResponse = {
          enabled: false,
          items: [],
        };
        return res as unknown as T;
      }
      case TAURI_COMMANDS.SUPERVISOR_RPC: {
        const res: SupervisorRpcResponse = {
          ok: false,
          error: "offline_mock",
          message: "Supervisor IPC unavailable outside Tauri runtime",
        };
        return res as unknown as T;
      }
      case TAURI_COMMANDS.PREFS_LOAD:
        return { ...this.prefs } as unknown as T;
      case TAURI_COMMANDS.PREFS_SAVE: {
        const nextPrefs = (args.prefs ?? args) as Partial<DesktopPrefs>;
        this.prefs = { ...this.prefs, ...nextPrefs };
        this.emit(TAURI_EVENTS.PREFS_CHANGED, { ...this.prefs });
        return { ...this.prefs } as unknown as T;
      }
      case TAURI_COMMANDS.WINDOW_TOGGLE_EDGE_DOCK: {
        const side = (args.side as EdgeDockSide | undefined) ?? this.prefs.dock_side;
        this.prefs = {
          ...this.prefs,
          docked: !this.prefs.docked,
          dock_side: side,
        };
        this.emit(TAURI_EVENTS.PREFS_CHANGED, { ...this.prefs });
        return { docked: this.prefs.docked, dock_side: this.prefs.dock_side } as unknown as T;
      }
      case TAURI_COMMANDS.WINDOW_TOGGLE_STEALTH: {
        this.powerState = {
          ...this.powerState,
          stealth_active: !this.powerState.stealth_active,
        };
        this.emit(TAURI_EVENTS.POWER_STATE, { ...this.powerState });
        return { stealth_active: this.powerState.stealth_active } as unknown as T;
      }
      case TAURI_COMMANDS.POWER_GET_GUARD_STATE:
        return { ...this.powerState } as unknown as T;
      case TAURI_COMMANDS.ASSET_READ_PACK_MANIFEST: {
        const manifest = createFallbackStaticManifest();
        const bundle: AssetPackBundle = {
          pack_id: manifest.packId,
          manifest,
          asset_base_url: "./assets",
          is_fallback_static: true,
          available_packs: [manifest.packId],
        };
        return bundle as unknown as T;
      }
      case TAURI_COMMANDS.WINDOW_SET_CLICK_THROUGH:
      case TAURI_COMMANDS.WINDOW_START_DRAG:
      case TAURI_COMMANDS.WINDOW_SET_POSITION:
      case TAURI_COMMANDS.WINDOW_OPEN_POPOVER:
      case TAURI_COMMANDS.WINDOW_CLOSE_POPOVER:
      case TAURI_COMMANDS.WINDOW_OPEN_PANEL:
        return undefined as unknown as T;
    }
  }
}

export function createTauriTransport(): IpcTransport {
  if (!isTauriRuntimeAvailable()) {
    return new OfflineMockTransport();
  }
  return {
    async invoke<T>(
      command: TauriCommandName,
      args?: Record<string, unknown>,
    ): Promise<T> {
      const { invoke } = await import("@tauri-apps/api/core");
      return invoke<T>(command, args);
    },
    async listen<T>(
      event: TauriEventName,
      handler: (payload: T) => void,
    ): Promise<UnlistenFn> {
      const { listen } = await import("@tauri-apps/api/event");
      return listen<T>(event, (ev) => {
        handler(ev.payload);
      });
    },
  };
}

export class DesktopIpcClient {
  private readonly transport: IpcTransport;

  constructor(transport?: IpcTransport) {
    this.transport = transport ?? createTauriTransport();
  }

  bridgeGetHealth(): Promise<DesktopHealthResponse> {
    return this.transport.invoke<DesktopHealthResponse>(
      TAURI_COMMANDS.BRIDGE_GET_HEALTH,
    );
  }

  bridgeGetState(): Promise<DesktopStateSnapshot> {
    return this.transport.invoke<DesktopStateSnapshot>(
      TAURI_COMMANDS.BRIDGE_GET_STATE,
    );
  }

  bridgeSendChat(rawText: string): Promise<DesktopChatSendResponse> {
    const text = rawText.trim();
    if (!text) {
      return Promise.reject(new Error("消息内容不能为空"));
    }
    if (text.length > DESKTOP_MAX_CHAT_TEXT_CHARS) {
      return Promise.reject(
        new Error(`消息长度不能超过 ${DESKTOP_MAX_CHAT_TEXT_CHARS} 字`),
      );
    }
    return this.transport.invoke<DesktopChatSendResponse>(
      TAURI_COMMANDS.BRIDGE_SEND_CHAT,
      { text },
    );
  }

  bridgeFeedPet(foodName?: string | null): Promise<DesktopFeedResult> {
    const cleaned = foodName ? foodName.trim().slice(0, DESKTOP_MAX_FOOD_NAME_CHARS) : "";
    return this.transport.invoke<DesktopFeedResult>(
      TAURI_COMMANDS.BRIDGE_FEED_PET,
      cleaned ? { food_name: cleaned } : {},
    );
  }

  bridgeSendTouch(event: DesktopTouchEvent): Promise<DesktopTouchResponse> {
    const payload: Record<string, unknown> = {
      zone: event.zone,
      gesture: event.gesture,
    };
    if (typeof event.client_ts === "number" && Number.isInteger(event.client_ts)) {
      payload.client_ts = event.client_ts;
    }
    return this.transport.invoke<DesktopTouchResponse>(
      TAURI_COMMANDS.BRIDGE_SEND_TOUCH,
      payload,
    );
  }

  bridgeListPendingMemories(limit = 20): Promise<DesktopPendingMemoriesResponse> {
    const safeLimit = Math.max(1, Math.min(20, Math.trunc(limit)));
    return this.transport.invoke<DesktopPendingMemoriesResponse>(
      TAURI_COMMANDS.BRIDGE_LIST_PENDING_MEMORIES,
      { limit: safeLimit },
    );
  }

  bridgeApproveMemory(candidateId: number): Promise<DesktopMemoryDecisionResponse> {
    if (!Number.isInteger(candidateId) || candidateId <= 0) {
      return Promise.reject(new Error("candidate_id 必须为正整数"));
    }
    return this.transport.invoke<DesktopMemoryDecisionResponse>(
      TAURI_COMMANDS.BRIDGE_APPROVE_MEMORY,
      { candidate_id: candidateId },
    );
  }

  bridgeRejectMemory(candidateId: number): Promise<DesktopMemoryDecisionResponse> {
    if (!Number.isInteger(candidateId) || candidateId <= 0) {
      return Promise.reject(new Error("candidate_id 必须为正整数"));
    }
    return this.transport.invoke<DesktopMemoryDecisionResponse>(
      TAURI_COMMANDS.BRIDGE_REJECT_MEMORY,
      { candidate_id: candidateId },
    );
  }

  bridgeGetDoctorSummary(): Promise<DesktopDoctorSummary> {
    return this.transport.invoke<DesktopDoctorSummary>(
      TAURI_COMMANDS.BRIDGE_GET_DOCTOR_SUMMARY,
    );
  }

  bridgeGetTurnTraces(limit = 50): Promise<TurnTraceRecentResponse> {
    const safeLimit = Math.max(1, Math.min(200, Math.trunc(limit)));
    return this.transport.invoke<TurnTraceRecentResponse>(
      TAURI_COMMANDS.BRIDGE_GET_TURN_TRACES,
      { limit: safeLimit },
    );
  }

  supervisorRpc<T = Record<string, unknown>>(
    method: string,
    params: Record<string, unknown> = {},
  ): Promise<SupervisorRpcResponse<T>> {
    return this.transport.invoke<SupervisorRpcResponse<T>>(
      TAURI_COMMANDS.SUPERVISOR_RPC,
      { method, params },
    );
  }

  windowSetClickThrough(enabled: boolean): Promise<void> {
    return this.transport.invoke<void>(
      TAURI_COMMANDS.WINDOW_SET_CLICK_THROUGH,
      { enabled },
    );
  }

  windowStartDrag(): Promise<void> {
    return this.transport.invoke<void>(TAURI_COMMANDS.WINDOW_START_DRAG);
  }

  windowSetPosition(x: number, y: number): Promise<void> {
    return this.transport.invoke<void>(TAURI_COMMANDS.WINDOW_SET_POSITION, {
      x: Math.round(x),
      y: Math.round(y),
    });
  }

  windowToggleEdgeDock(
    side?: EdgeDockSide,
  ): Promise<{ docked: boolean; dock_side: EdgeDockSide } | void> {
    return this.transport.invoke(
      TAURI_COMMANDS.WINDOW_TOGGLE_EDGE_DOCK,
      side ? { side } : {},
    );
  }

  windowOpenPopover(payload: PopoverOpenPayload = {}): Promise<void> {
    return this.transport.invoke<void>(
      TAURI_COMMANDS.WINDOW_OPEN_POPOVER,
      payload as Record<string, unknown>,
    );
  }

  windowClosePopover(): Promise<void> {
    return this.transport.invoke<void>(TAURI_COMMANDS.WINDOW_CLOSE_POPOVER);
  }

  windowOpenPanel(tab: PanelTab = "overview"): Promise<void> {
    return this.transport.invoke<void>(TAURI_COMMANDS.WINDOW_OPEN_PANEL, {
      tab,
    });
  }

  windowToggleStealth(): Promise<{ stealth_active: boolean } | void> {
    return this.transport.invoke(TAURI_COMMANDS.WINDOW_TOGGLE_STEALTH);
  }

  prefsLoad(): Promise<DesktopPrefs> {
    return this.transport.invoke<DesktopPrefs>(TAURI_COMMANDS.PREFS_LOAD);
  }

  prefsSave(prefs: Partial<DesktopPrefs>): Promise<DesktopPrefs> {
    return this.transport.invoke<DesktopPrefs>(TAURI_COMMANDS.PREFS_SAVE, {
      prefs,
    });
  }

  async assetReadPackManifest(packId?: string): Promise<AssetPackBundle> {
    const rawBundle = await this.transport.invoke<AssetPackBundle>(
      TAURI_COMMANDS.ASSET_READ_PACK_MANIFEST,
      packId ? { pack_id: packId } : {},
    );
    const validated = parseAndValidateManifest(rawBundle.manifest);
    return {
      ...rawBundle,
      manifest: validated,
    };
  }

  powerGetGuardState(): Promise<PowerGuardState> {
    return this.transport.invoke<PowerGuardState>(
      TAURI_COMMANDS.POWER_GET_GUARD_STATE,
    );
  }

  onBridgeEvent(
    handler: (envelope: DesktopEventEnvelope) => void,
  ): Promise<UnlistenFn> {
    return this.transport.listen<DesktopEventEnvelope>(
      TAURI_EVENTS.BRIDGE_EVENT,
      handler,
    );
  }

  onBridgeConnection(
    handler: (state: BridgeConnectionState) => void,
  ): Promise<UnlistenFn> {
    return this.transport.listen<BridgeConnectionState>(
      TAURI_EVENTS.BRIDGE_CONNECTION,
      handler,
    );
  }

  onPowerState(
    handler: (state: PowerGuardState) => void,
  ): Promise<UnlistenFn> {
    return this.transport.listen<PowerGuardState>(
      TAURI_EVENTS.POWER_STATE,
      handler,
    );
  }

  onPrefsChanged(handler: (prefs: DesktopPrefs) => void): Promise<UnlistenFn> {
    return this.transport.listen<DesktopPrefs>(
      TAURI_EVENTS.PREFS_CHANGED,
      handler,
    );
  }

  onPopoverOpen(
    handler: (payload: PopoverOpenPayload) => void,
  ): Promise<UnlistenFn> {
    return this.transport.listen<PopoverOpenPayload>(
      TAURI_EVENTS.POPOVER_OPEN,
      handler,
    );
  }
}
