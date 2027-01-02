import { afterEach, describe, expect, it, vi } from "vitest";
import {
  DesktopIpcClient,
  createOfflineMockSnapshot,
  type IpcTransport,
} from "../src/bridge/tauri_ipc";
import {
  SENSITIVE_MASK,
  SupervisorClient,
  buildSafeConfigPatch,
  classifySupervisorError,
  filterSupervisorLogs,
  redactSupervisorErrorText,
  type SupervisorConfigSpec,
  type SupervisorConfigValueEntry,
  type SupervisorLogItem,
} from "../src/bridge/supervisor_client";
import {
  createDefaultDesktopPrefs,
  createDefaultPowerGuardState,
  createFallbackStaticManifest,
  type AssetPackBundle,
  type DesktopDoctorSummary,
  type DesktopMemoryCandidateView,
  type DesktopMemoryDecisionResponse,
  type DesktopPrefs,
  type SupervisorRpcResponse,
  type TurnTraceItem,
  type TurnTraceRecentResponse,
} from "../src/types";
import {
  PanelController,
  normalizePanelTab,
  resolvePanelTab,
} from "../src/windows/panel/panel_controller";
import { mountPanelWindow } from "../src/windows/panel/panel_view";

function makeDeferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

const SAMPLE_SCHEMA: SupervisorConfigSpec[] = [
  {
    key: "NAPCAT_WS_URL",
    value_type: "url",
    default: "ws://localhost:3001",
    sensitive: false,
    restart_required: true,
    allowed: [],
    minimum: null,
    maximum: null,
  },
  {
    key: "NAPCAT_ACCESS_TOKEN",
    value_type: "string",
    default: "",
    sensitive: true,
    restart_required: true,
    allowed: [],
    minimum: null,
    maximum: null,
  },
  {
    key: "LLM_PROVIDER",
    value_type: "enum",
    default: "gemini",
    sensitive: false,
    restart_required: true,
    allowed: ["gemini", "openai_compat"],
    minimum: null,
    maximum: null,
  },
  {
    key: "GEMINI_API_KEY",
    value_type: "string",
    default: "",
    sensitive: true,
    restart_required: true,
    allowed: [],
    minimum: null,
    maximum: null,
  },
  {
    key: "ENABLE_SATIETY",
    value_type: "bool",
    default: "true",
    sensitive: false,
    restart_required: false,
    allowed: [],
    minimum: null,
    maximum: null,
  },
  {
    key: "MESSAGE_DEBOUNCE_SECONDS",
    value_type: "float",
    default: "1.8",
    sensitive: false,
    restart_required: false,
    allowed: [],
    minimum: 0,
    maximum: 15,
  },
  {
    key: "TELEMETRY_TTL_DAYS",
    value_type: "int",
    default: "14",
    sensitive: false,
    restart_required: false,
    allowed: [],
    minimum: 1,
    maximum: 90,
  },
];

const SAMPLE_VALUES: Record<string, SupervisorConfigValueEntry> = {
  NAPCAT_WS_URL: {
    is_sensitive: false,
    value: "ws://localhost:3001",
    restart_required: true,
  },
  NAPCAT_ACCESS_TOKEN: {
    is_sensitive: true,
    has_value: true,
    masked: SENSITIVE_MASK,
    restart_required: true,
  },
  LLM_PROVIDER: {
    is_sensitive: false,
    value: "gemini",
    restart_required: true,
  },
  GEMINI_API_KEY: {
    is_sensitive: true,
    has_value: true,
    masked: SENSITIVE_MASK,
    restart_required: true,
  },
  ENABLE_SATIETY: {
    is_sensitive: false,
    value: "true",
    restart_required: false,
  },
  MESSAGE_DEBOUNCE_SECONDS: {
    is_sensitive: false,
    value: "1.8",
    restart_required: false,
  },
  TELEMETRY_TTL_DAYS: {
    is_sensitive: false,
    value: "14",
    restart_required: false,
  },
};

function makeFallbackBundle(): AssetPackBundle {
  return {
    pack_id: "catgirl_default",
    manifest: createFallbackStaticManifest(),
    asset_base_url: "https://asset.localhost/packs/catgirl_default",
    is_fallback_static: false,
    available_packs: ["catgirl_default", "fallback_static"],
  };
}

function makeCandidate(
  id: number,
  overrides: Partial<DesktopMemoryCandidateView> = {},
): DesktopMemoryCandidateView {
  return {
    candidate_id: id,
    category: "preference",
    summary: `主人喜欢手冲拿铁 #${id}`,
    source_kind: "user_explicit",
    confidence: 0.92,
    conflict_status: "none",
    conflict_target_ids: [],
    evidence_count: 2,
    created_at: 1700000000,
    expires_at: Math.floor(Date.now() / 1000) + 3600,
    ...overrides,
  };
}

interface MockHarnessOptions {
  bridgeOnline?: boolean;
  memories?: DesktopMemoryCandidateView[];
  approveHandler?: (candidateId: number) => Promise<DesktopMemoryDecisionResponse>;
  rejectHandler?: (candidateId: number) => Promise<DesktopMemoryDecisionResponse>;
  doctorHandler?: () => Promise<DesktopDoctorSummary>;
  turnTracesHandler?: (limit: number) => Promise<TurnTraceRecentResponse>;
  supervisorHandler?: (
    method: string,
    params: Record<string, unknown>,
  ) => Promise<SupervisorRpcResponse>;
  prefsSaveHandler?: (patch: Partial<DesktopPrefs>) => Promise<DesktopPrefs>;
}

function createPanelHarness(options: MockHarnessOptions = {}) {
  let prefs: DesktopPrefs = createDefaultDesktopPrefs();
  let memories = [...(options.memories ?? [])];
  const invokeCalls: Array<{ command: string; args?: Record<string, unknown> }> = [];
  const listeners = new Map<string, Set<(payload: unknown) => void>>();

  const transport: IpcTransport = {
    invoke: vi.fn(async (command: string, args?: Record<string, unknown>) => {
      invokeCalls.push({ command, args });
      switch (command) {
        case "prefs_load":
          return { ...prefs };
        case "prefs_save": {
          const patch = ((args?.prefs ?? {}) as Partial<DesktopPrefs>);
          if (options.prefsSaveHandler) {
            const saved = await options.prefsSaveHandler(patch);
            prefs = { ...saved };
            return saved;
          }
          prefs = { ...prefs, ...patch };
          return { ...prefs };
        }
        case "power_get_guard_state":
          return createDefaultPowerGuardState();
        case "asset_read_pack_manifest":
          return makeFallbackBundle();
        case "bridge_get_state": {
          if (options.bridgeOnline === false) {
            throw new Error("bridge discovery file unavailable");
          }
          return createOfflineMockSnapshot({
            pending_approval_count: memories.length,
          });
        }
        case "bridge_list_pending_memories": {
          if (options.bridgeOnline === false) {
            throw new Error("bridge offline");
          }
          return { items: [...memories], count: memories.length };
        }
        case "bridge_approve_memory": {
          const cid = Number(args?.candidate_id ?? 0);
          if (options.approveHandler) {
            return options.approveHandler(cid);
          }
          memories = memories.filter((m) => m.candidate_id !== cid);
          return {
            ok: true,
            action: "approve",
            candidate_id: cid,
            result: "approved",
            deep_memory_id: 900 + cid,
          };
        }
        case "bridge_reject_memory": {
          const cid = Number(args?.candidate_id ?? 0);
          if (options.rejectHandler) {
            return options.rejectHandler(cid);
          }
          memories = memories.filter((m) => m.candidate_id !== cid);
          return {
            ok: true,
            action: "reject",
            candidate_id: cid,
            result: "rejected",
            tombstone_written: true,
          };
        }
        case "bridge_get_doctor_summary": {
          if (options.doctorHandler) {
            return options.doctorHandler();
          }
          return {
            schema_version: 1,
            mode: "offline",
            summary: { pass: 3, warn: 1, fail: 0, skipped: 0 },
            checks: [
              {
                name: "bridge_auth",
                status: "PASS",
                error_category: "",
                advice: "",
              },
              {
                name: "napcat_ws",
                status: "WARN",
                error_category: "network",
                advice: "请确认 NapCat 已开启本地 WebSocket 服务",
              },
            ],
            checked_at: 1700001234,
            exit_code: 0,
          } satisfies DesktopDoctorSummary;
        }
        case "bridge_get_turn_traces": {
          const limit = Number(args?.limit ?? 50);
          if (options.turnTracesHandler) {
            return options.turnTracesHandler(limit);
          }
          return {
            enabled: false,
            items: [],
          } satisfies TurnTraceRecentResponse;
        }
        case "supervisor_rpc": {
          const method = String(args?.method ?? "");
          const params = (args?.params ?? {}) as Record<string, unknown>;
          if (options.supervisorHandler) {
            return options.supervisorHandler(method, params);
          }
          if (method === "status") {
            return {
              ok: true,
              result: {
                state: "RUNNING",
                pid: 4100,
                child_pid: 4200,
                started_at: 100.5,
                pending_restart: false,
                crash_count: 0,
              },
            };
          }
          if (method === "config.get") {
            return {
              ok: true,
              result: {
                schema: SAMPLE_SCHEMA,
                values: SAMPLE_VALUES,
              },
            };
          }
          if (method === "logs") {
            return {
              ok: true,
              result: {
                items: [
                  { level: "INFO", message: "MUAI started pid=4200" },
                  { level: "ERROR", message: "[ERROR] provider timeout" },
                ],
              },
            };
          }
          return { ok: true, result: {} };
        }
        case "window_toggle_edge_dock": {
          const side = (args?.side as "left" | "right" | undefined) ?? prefs.dock_side;
          prefs = { ...prefs, docked: !prefs.docked, dock_side: side };
          return { docked: prefs.docked, dock_side: prefs.dock_side };
        }
        default:
          return undefined;
      }
    }) as IpcTransport["invoke"],
    listen: vi.fn(async (event: string, handler: (payload: unknown) => void) => {
      let set = listeners.get(event);
      if (!set) {
        set = new Set();
        listeners.set(event, set);
      }
      set.add(handler);
      return () => {
        set?.delete(handler);
      };
    }) as IpcTransport["listen"],
  };

  return {
    ipc: new DesktopIpcClient(transport),
    transport,
    invokeCalls,
    setMemories(next: DesktopMemoryCandidateView[]) {
      memories = [...next];
    },
    emitEvent(event: string, payload: unknown) {
      const set = listeners.get(event);
      if (set) {
        for (const fn of [...set]) {
          fn(payload);
        }
      }
    },
  };
}

afterEach(() => {
  vi.useRealTimers();
});

describe("buildSafeConfigPatch whitelist & sensitive mask anti-writeback", () => {
  it("never writes back sensitive mask or empty string, omits unchanged keys, and accepts new sensitive replacement", () => {
    const res1 = buildSafeConfigPatch(SAMPLE_SCHEMA, SAMPLE_VALUES, {
      NAPCAT_WS_URL: "ws://localhost:3001", // unchanged
      NAPCAT_ACCESS_TOKEN: SENSITIVE_MASK, // MUST NOT write back!
      GEMINI_API_KEY: "   ", // empty/whitespace MUST NOT write back!
      ENABLE_SATIETY: "false", // changed
    });

    expect(res1.ok).toBe(true);
    expect(res1.patch).toEqual({ ENABLE_SATIETY: "false" });
    expect(res1.skippedSensitiveKeys).toEqual(
      expect.arrayContaining(["NAPCAT_ACCESS_TOKEN", "GEMINI_API_KEY"]),
    );
    expect(res1.restartRequired).toBe(false);

    const res2 = buildSafeConfigPatch(SAMPLE_SCHEMA, SAMPLE_VALUES, {
      GEMINI_API_KEY: "brand-new-secret-value",
      NAPCAT_ACCESS_TOKEN: SENSITIVE_MASK,
    });

    expect(res2.ok).toBe(true);
    expect(res2.patch).toEqual({ GEMINI_API_KEY: "brand-new-secret-value" });
    expect(res2.patch).not.toHaveProperty("NAPCAT_ACCESS_TOKEN");
    expect(res2.restartRequired).toBe(true);
  });

  it("rejects unregistered keys and enforces client-side type/range validation", () => {
    const res = buildSafeConfigPatch(SAMPLE_SCHEMA, SAMPLE_VALUES, {
      UNREGISTERED_PRIVATE_KEY: "hack",
      NAPCAT_WS_URL: "ftp://invalid-scheme",
      LLM_PROVIDER: "unknown_provider",
      ENABLE_SATIETY: "maybe",
      MESSAGE_DEBOUNCE_SECONDS: "99.5",
      TELEMETRY_TTL_DAYS: "3.5",
    });

    expect(res.ok).toBe(false);
    expect(res.unknownKeys).toEqual(["UNREGISTERED_PRIVATE_KEY"]);
    expect(Object.keys(res.errors)).toEqual(
      expect.arrayContaining([
        "UNREGISTERED_PRIVATE_KEY",
        "NAPCAT_WS_URL",
        "LLM_PROVIDER",
        "ENABLE_SATIETY",
        "MESSAGE_DEBOUNCE_SECONDS",
        "TELEMETRY_TTL_DAYS",
      ]),
    );
  });
});

describe("filterSupervisorLogs & classifySupervisorError", () => {
  it("splits logs accurately into all / bot / error streams with keyword search", () => {
    const logs: SupervisorLogItem[] = [
      { level: "INFO", message: "MUAI started pid=1001" },
      { level: "WARNING", message: "Rate limit nearing threshold" },
      { level: "ERROR", message: "[ERROR] provider timeout on chat turn" },
      { level: "INFO", message: "Traceback (most recent call last): RuntimeError" },
      { level: "CRITICAL", message: "Worker exited unexpectedly" },
    ];

    expect(filterSupervisorLogs(logs, "all")).toHaveLength(5);
    expect(filterSupervisorLogs(logs, "bot")).toEqual([
      { level: "INFO", message: "MUAI started pid=1001" },
      { level: "WARNING", message: "Rate limit nearing threshold" },
    ]);
    expect(filterSupervisorLogs(logs, "error")).toHaveLength(3);
    expect(filterSupervisorLogs(logs, "error", "timeout")).toEqual([
      { level: "ERROR", message: "[ERROR] provider timeout on chat turn" },
    ]);
    expect(filterSupervisorLogs(logs, "bot", "rate")).toEqual([
      { level: "WARNING", message: "Rate limit nearing threshold" },
    ]);
  });

  it("classifies Supervisor degraded states cleanly", () => {
    expect(
      classifySupervisorError({ ok: false, error: "discovery_missing" }).kind,
    ).toBe("discovery_missing");
    expect(
      classifySupervisorError({ ok: false, error: "discovery_stale" }).kind,
    ).toBe("discovery_stale");
    expect(classifySupervisorError({ ok: false, error: "timeout" }).kind).toBe(
      "timeout",
    );
    expect(
      classifySupervisorError({ ok: false, error: "unauthorized" }).kind,
    ).toBe("unauthorized");
    expect(
      classifySupervisorError({ ok: false, error: "invalid_config" }).kind,
    ).toBe("invalid_config");
    expect(
      classifySupervisorError({ ok: false, error: "offline_mock" }).kind,
    ).toBe("offline_mock");
    expect(
      classifySupervisorError(
        { ok: false, error: "internal_error", message: "FAILED" },
        {
          state: "FAILED",
          pid: 1,
          child_pid: null,
          started_at: null,
          pending_restart: false,
          crash_count: 5,
        },
      ).kind,
    ).toBe("child_crashed");
  });

  it("normalizes both updated and updated_keys from Supervisor config.update", async () => {
    const rpcSpy = vi.fn(async () => ({
      ok: true,
      result: {
        updated: ["ENABLE_SATIETY"],
        restart_required: false,
        pending_restart: false,
      },
    })) as unknown as DesktopIpcClient["supervisorRpc"];
    const client = new SupervisorClient({ supervisorRpc: rpcSpy });
    const res = await client.updateConfig({ ENABLE_SATIETY: "false" });
    expect(res.ok).toBe(true);
    if (res.ok) {
      expect(res.data.updated_keys).toEqual(["ENABLE_SATIETY"]);
    }
  });

  it("redacts submitted secrets, API keys, and cookies from RPC errors/rejections and omits raw payloads", async () => {
    expect(
      redactSupervisorErrorText(
        "failed: AIzaSyTestKey123456 token=myTok99 cookie: session=xyz",
        ["custom-ultra-secret"],
      ),
    ).toBe("failed: <redacted> token=<redacted> cookie: <redacted>");

    const redactedJson = redactSupervisorErrorText(
      '{"password":"pw_secret_1","api_key": "ak_secret_2","cookie":"sid_secret_3"}',
    );
    expect(redactedJson).not.toContain("pw_secret_1");
    expect(redactedJson).not.toContain("ak_secret_2");
    expect(redactedJson).not.toContain("sid_secret_3");
    expect(redactedJson).toContain('"password":<redacted>');
    expect(redactedJson).toContain('"api_key": <redacted>');
    expect(redactedJson).toContain('"cookie":<redacted>');

    const cookieRpc = vi.fn(async () => ({
      ok: false,
      error: "invalid_config",
      message: "invalid value cookie_secret_val for field",
    })) as unknown as DesktopIpcClient["supervisorRpc"];
    const cookieClient = new SupervisorClient({ supervisorRpc: cookieRpc });
    const cookieRes = await cookieClient.updateConfig({
      SESSION_COOKIE: "cookie_secret_val",
    });
    expect(cookieRes.ok).toBe(false);
    expect("raw" in cookieRes).toBe(false);
    if (!cookieRes.ok) {
      expect(cookieRes.error.detail).toContain("<redacted>");
      expect(cookieRes.error.detail).not.toContain("cookie_secret_val");
    }

    const errRpc = vi.fn(async () => ({
      ok: false,
      error: "invalid_config",
      message:
        "rejected GEMINI_API_KEY=sk-secret-987654321 and NAPCAT_ACCESS_TOKEN=custom-ultra-secret",
    })) as unknown as DesktopIpcClient["supervisorRpc"];
    const client1 = new SupervisorClient({ supervisorRpc: errRpc });
    const res1 = await client1.updateConfig(
      {
        GEMINI_API_KEY: "sk-secret-987654321",
        NAPCAT_ACCESS_TOKEN: "custom-ultra-secret",
      },
      ["custom-ultra-secret"],
    );

    expect(res1.ok).toBe(false);
    expect("raw" in res1).toBe(false);
    if (!res1.ok) {
      expect(res1.error.detail).toContain("<redacted>");
      expect(res1.error.detail).not.toContain("sk-secret-987654321");
      expect(res1.error.detail).not.toContain("custom-ultra-secret");
    }

    const rejectRpc = vi.fn(async () => {
      throw new Error(
        "ipc failed while sending sk-secret-987654321 and custom-ultra-secret (Cookie: sid=abc)",
      );
    }) as unknown as DesktopIpcClient["supervisorRpc"];
    const client2 = new SupervisorClient({ supervisorRpc: rejectRpc });
    const res2 = await client2.updateConfig(
      {
        GEMINI_API_KEY: "sk-secret-987654321",
        NAPCAT_ACCESS_TOKEN: "custom-ultra-secret",
      },
      ["custom-ultra-secret"],
    );

    expect(res2.ok).toBe(false);
    expect("raw" in res2).toBe(false);
    if (!res2.ok) {
      expect(res2.error.detail).toContain("<redacted>");
      expect(res2.error.detail).not.toContain("sk-secret-987654321");
      expect(res2.error.detail).not.toContain("custom-ultra-secret");
      expect(res2.error.detail).not.toContain("sid=abc");
    }
  });
});

describe("PanelController memory approval flow", () => {
  it("approves and rejects candidates cleanly, guards double-click, and triggers resync", async () => {
    const c1 = makeCandidate(101);
    const c2 = makeCandidate(102, {
      conflict_status: "potential_conflict",
      conflict_target_ids: [12],
    });
    const deferredApprove = makeDeferred<DesktopMemoryDecisionResponse>();
    let approveCalls = 0;

    const harness = createPanelHarness({
      memories: [c1, c2],
      approveHandler: async () => {
        approveCalls += 1;
        return deferredApprove.promise;
      },
    });

    const ctrl = new PanelController(harness.ipc, { initialTab: "memory" });
    await ctrl.start();
    expect(ctrl.getState().memories).toHaveLength(2);

    // Double-click approve on candidate 101 while first request is in-flight
    const p1 = ctrl.approveMemory(101);
    const p2 = ctrl.approveMemory(101);
    expect(ctrl.getState().memoryInFlightIds).toEqual([101]);
    expect(approveCalls).toBe(1);

    harness.setMemories([c2]);
    deferredApprove.resolve({
      ok: true,
      action: "approve",
      candidate_id: 101,
      result: "approved",
      deep_memory_id: 777,
    });
    const [r1, r2] = await Promise.all([p1, p2]);
    expect(r1?.ok).toBe(true);
    expect(r2).toBeNull();
    expect(ctrl.getState().memoryInFlightIds).toEqual([]);
    expect(ctrl.getState().memoryBanner?.tone).toBe("success");
    expect(ctrl.getState().memories.map((m) => m.candidate_id)).toEqual([102]);

    // Reject candidate 102 -> tombstone
    const rej = await ctrl.rejectMemory(102);
    expect(rej?.tombstone_written).toBe(true);
    expect(ctrl.getState().memoryBanner?.text).toContain("墓碑");
    expect(ctrl.getState().memories).toEqual([]);

    // Confirm manual resync calls hit bridge_get_state
    const stateReads = harness.invokeCalls.filter(
      (c) => c.command === "bridge_get_state",
    );
    expect(stateReads.length).toBeGreaterThanOrEqual(2);

    ctrl.dispose();
  });

  it("handles idempotent conflicts (already_promoted / expired) calmly and refreshes list", async () => {
    const c1 = makeCandidate(201);
    const c2 = makeCandidate(202);
    const harness = createPanelHarness({
      memories: [c1, c2],
      approveHandler: async (cid) => {
        harness.setMemories([c2]);
        return {
          ok: false,
          action: "approve",
          candidate_id: cid,
          result: "already_promoted",
        };
      },
      rejectHandler: async (cid) => {
        harness.setMemories([]);
        return {
          ok: false,
          action: "reject",
          candidate_id: cid,
          result: "expired",
        };
      },
    });

    const ctrl = new PanelController(harness.ipc, { initialTab: "memory" });
    await ctrl.start();

    await ctrl.approveMemory(201);
    expect(ctrl.getState().memoryBanner?.tone).toBe("info");
    expect(ctrl.getState().memoryBanner?.text).toContain("此前已审批通过");
    expect(ctrl.getState().memories.map((m) => m.candidate_id)).toEqual([202]);

    await ctrl.rejectMemory(202);
    expect(ctrl.getState().memoryBanner?.tone).toBe("warn");
    expect(ctrl.getState().memoryBanner?.text).toContain("已过期");
    expect(ctrl.getState().memories).toEqual([]);

    ctrl.dispose();
  });
});

describe("PanelController degraded states, FAILED recovery, config anti-writeback, doctor & hotkey rollback", () => {
  it("handles bridge disconnected and Supervisor discovery_missing gracefully", async () => {
    const harness = createPanelHarness({
      bridgeOnline: false,
      supervisorHandler: async () => ({
        ok: false,
        error: "discovery_missing",
        message: "supervisor discovery file unavailable",
      }),
    });

    const ctrl = new PanelController(harness.ipc, { initialTab: "config" });
    await ctrl.start();

    expect(ctrl.getState().sync.connected).toBe(false);
    expect(ctrl.getState().sync.lastError).toBeTruthy();
    expect(ctrl.getState().supervisorStatus).toBeNull();
    expect(ctrl.getState().supervisorError?.kind).toBe("discovery_missing");
    expect(ctrl.getState().configSchema).toEqual([]);

    ctrl.dispose();
  });

  it("supports FAILED manual recovery, STOPPED startCore, and safe config save without sensitive mask writeback", async () => {
    let currentProcState = "FAILED";
    let pendingRestart = false;
    const rpcLog: Array<{ method: string; params: Record<string, unknown> }> = [];

    const harness = createPanelHarness({
      supervisorHandler: async (method, params) => {
        rpcLog.push({ method, params });
        if (method === "status") {
          return {
            ok: true,
            result: {
              state: currentProcState,
              pid: 5000,
              child_pid: currentProcState === "RUNNING" ? 5001 : null,
              started_at: 123,
              pending_restart: pendingRestart,
              crash_count: currentProcState === "FAILED" ? 5 : 0,
            },
          };
        }
        if (method === "restart" || method === "start") {
          currentProcState = "RUNNING";
          if (method === "restart") {
            pendingRestart = false;
          }
          return {
            ok: true,
            result: {
              state: "RUNNING",
              pid: 5000,
              child_pid: 5001,
              started_at: 125,
              pending_restart: pendingRestart,
              crash_count: 0,
            },
          };
        }
        if (method === "stop") {
          currentProcState = "STOPPED";
          return {
            ok: true,
            result: {
              state: "STOPPED",
              pid: 5000,
              child_pid: null,
              started_at: null,
              pending_restart: pendingRestart,
              crash_count: 0,
            },
          };
        }
        if (method === "config.get") {
          return {
            ok: true,
            result: { schema: SAMPLE_SCHEMA, values: SAMPLE_VALUES },
          };
        }
        if (method === "config.update") {
          const vals = (params.values ?? {}) as Record<string, string>;
          const needsRestart = "LLM_PROVIDER" in vals;
          if (needsRestart) {
            pendingRestart = true;
          }
          return {
            ok: true,
            result: {
              updated: Object.keys(vals),
              restart_required: needsRestart,
              pending_restart: pendingRestart,
            },
          };
        }
        return { ok: true, result: {} };
      },
    });

    const ctrl = new PanelController(harness.ipc, { initialTab: "config" });
    await ctrl.start();

    expect(ctrl.getState().supervisorStatus?.state).toBe("FAILED");
    // Sensitive drafts MUST start empty, never prefilled with mask
    expect(ctrl.getState().configDraft.GEMINI_API_KEY).toBe("");
    expect(ctrl.getState().configDraft.NAPCAT_ACCESS_TOKEN).toBe("");

    // Manual recovery from FAILED
    const recovered = await ctrl.recoverFailedCore();
    expect(recovered).toBe(true);
    expect(ctrl.getState().supervisorStatus?.state).toBe("RUNNING");
    expect(ctrl.getState().supervisorBanner?.tone).toBe("success");

    // Stop then startCore()
    await ctrl.stopCore();
    expect(ctrl.getState().supervisorStatus?.state).toBe("STOPPED");
    await ctrl.startCore();
    expect(ctrl.getState().supervisorStatus?.state).toBe("RUNNING");
    expect(rpcLog.some((r) => r.method === "start")).toBe(true);

    // Attempt to paste mask into sensitive field + update one plain field -> mask NEVER submitted!
    ctrl.setConfigDraftValue("GEMINI_API_KEY", SENSITIVE_MASK);
    ctrl.setConfigDraftValue("LLM_PROVIDER", "openai_compat");
    const saved = await ctrl.saveConfig();
    expect(saved).toBe(true);

    const updateCall = rpcLog.find((r) => r.method === "config.update");
    expect(updateCall).toBeDefined();
    expect(updateCall?.params).toEqual({
      values: { LLM_PROVIDER: "openai_compat" },
    });
    expect(ctrl.getState().configBanner?.text).toContain("备份");
    expect(ctrl.getState().configNeedsRestartHint).toBe(true);

    ctrl.dispose();
  });

  it("loads doctor summary on logs tab and displays hotkey rollback error cleanly on settings tab", async () => {
    const harness = createPanelHarness({
      prefsSaveHandler: async (patch) => {
        if (patch.stealth_hotkey === "Ctrl+Alt+Bad") {
          throw new Error(
            "failed to register global stealth hotkey 'Ctrl+Alt+Bad'",
          );
        }
        return { ...createDefaultDesktopPrefs(), ...patch };
      },
    });

    const ctrl = new PanelController(harness.ipc, { initialTab: "logs" });
    await ctrl.start();

    expect(ctrl.getState().doctorSummary?.summary.pass).toBe(3);
    expect(ctrl.getState().doctorSummary?.checks).toHaveLength(2);

    ctrl.setActiveTab("settings");
    const originalHotkey = ctrl.getState().prefs.stealth_hotkey;
    const ok = await ctrl.saveLocalPrefs({ stealth_hotkey: "Ctrl+Alt+Bad" });
    expect(ok).toBe(false);
    // Original working hotkey preserved, rollback banner shown
    expect(ctrl.getState().prefs.stealth_hotkey).toBe(originalHotkey);
    expect(ctrl.getState().settingsBanner?.tone).toBe("error");
    expect(ctrl.getState().settingsBanner?.text).toContain("回滚");
    expect(ctrl.getState().settingsBanner?.text).toContain("Ctrl+Alt+Bad");

    // Valid pack switch succeeds
    const packSaved = await ctrl.saveLocalPrefs({ pack_id: "fallback_static" });
    expect(packSaved).toBe(true);
    expect(ctrl.getState().prefs.pack_id).toBe("fallback_static");

    ctrl.dispose();
  });

  it("recovers busy/loading flags cleanly and redacts secrets when injected SupervisorClient throws", async () => {
    const harness = createPanelHarness();
    const throwingSupervisor = {
      getStatus: vi
        .fn()
        .mockResolvedValueOnce({
          ok: true,
          data: {
            state: "STOPPED",
            pid: 5100,
            child_pid: null,
            started_at: null,
            pending_restart: false,
            crash_count: 0,
          },
        })
        .mockRejectedValue(new Error("status boom")),
      getConfig: vi.fn().mockResolvedValueOnce({
        ok: true,
        data: { schema: SAMPLE_SCHEMA, values: SAMPLE_VALUES },
      }),
      updateConfig: vi
        .fn()
        .mockRejectedValue(
          new Error("unexpected throw echoing sk-secret-987654321"),
        ),
      startCore: vi.fn().mockRejectedValue(new Error("startCore crash")),
      stopCore: vi.fn().mockRejectedValue(new Error("stopCore crash")),
      restartCore: vi.fn().mockRejectedValue(new Error("restartCore crash")),
      recoverFromFailed: vi.fn().mockRejectedValue(new Error("recover crash")),
      getLogs: vi.fn().mockRejectedValue(new Error("logs boom")),
      healthCheck: vi.fn(),
    } as unknown as SupervisorClient;

    const ctrl = new PanelController(harness.ipc, {
      initialTab: "config",
      supervisor: throwingSupervisor,
    });
    await ctrl.start();

    // 1. saveConfig throws -> configSaving cleared, error banner set, secret redacted
    ctrl.setConfigDraftValue("GEMINI_API_KEY", "sk-secret-987654321");
    const saved = await ctrl.saveConfig();
    expect(saved).toBe(false);
    expect(ctrl.getState().configSaving).toBe(false);
    expect(ctrl.getState().configBanner?.tone).toBe("error");
    expect(ctrl.getState().configBanner?.text).toContain("<redacted>");
    expect(ctrl.getState().configBanner?.text).not.toContain("sk-secret-987654321");

    // 2. startCore throws -> supervisorBusy cleared, error banner & supervisorError set
    const started = await ctrl.startCore();
    expect(started).toBe(false);
    expect(ctrl.getState().supervisorBusy).toBe(false);
    expect(ctrl.getState().supervisorBanner?.tone).toBe("error");
    expect(ctrl.getState().supervisorError).not.toBeNull();

    // 3. refreshLogs throws -> logsLoading cleared, logsError set
    await ctrl.refreshLogs();
    expect(ctrl.getState().logsLoading).toBe(false);
    expect(ctrl.getState().logsError).not.toBeNull();

    // 4. refreshConfigAndStatus / refreshSupervisorStatus throw -> configLoading cleared
    await ctrl.refreshConfigAndStatus();
    expect(ctrl.getState().configLoading).toBe(false);
    expect(ctrl.getState().supervisorError).not.toBeNull();

    await ctrl.refreshSupervisorStatus();
    expect(ctrl.getState().supervisorStatus).toBeNull();
    expect(ctrl.getState().supervisorError).not.toBeNull();

    ctrl.dispose();
  });
});

describe("PanelController & mountPanelWindow lifecycle, polling & abort safety", () => {
  it("runs log auto-poll only while logs tab is active and stops timers on tab switch or dispose", async () => {
    vi.useFakeTimers();
    let logPollCalls = 0;
    const harness = createPanelHarness({
      supervisorHandler: async (method) => {
        if (method === "logs") {
          logPollCalls += 1;
          return {
            ok: true,
            result: { items: [{ level: "INFO", message: `line ${logPollCalls}` }] },
          };
        }
        return { ok: true, result: {} };
      },
    });

    const ctrl = new PanelController(harness.ipc, {
      initialTab: "logs",
      logPollIntervalMs: 500,
    });
    await ctrl.start();
    const initialCalls = logPollCalls;
    expect(initialCalls).toBe(1);

    await vi.advanceTimersByTimeAsync(1100);
    expect(logPollCalls).toBeGreaterThanOrEqual(3);

    // Switch away to overview -> timer MUST stop
    const beforeSwitch = logPollCalls;
    ctrl.setActiveTab("overview");
    await vi.advanceTimersByTimeAsync(1500);
    expect(logPollCalls).toBe(beforeSwitch);

    // Switch back to logs, then dispose -> timer MUST stop
    ctrl.setActiveTab("logs");
    await Promise.resolve();
    const beforeDispose = logPollCalls;
    ctrl.dispose();
    await vi.advanceTimersByTimeAsync(2000);
    expect(logPollCalls).toBe(beforeDispose);
  });

  it("aborts mountPanelWindow mid-init cleanly and ignores late async responses after dispose", async () => {
    const createStubElement = () => {
      const el: Record<string, unknown> = {
        className: "",
        dataset: {} as Record<string, string>,
        style: {} as Record<string, string>,
        textContent: "",
        title: "",
        type: "",
        value: "",
        checked: false,
        disabled: false,
        classList: {
          add: vi.fn(),
          remove: vi.fn(),
          toggle: vi.fn(),
        },
        setAttribute: vi.fn(),
        append: vi.fn(),
        replaceChildren: vi.fn(),
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
      };
      return el;
    };

    const originalDoc = globalThis.document;
    const originalWin = globalThis.window;
    const winListeners = new Map<string, Set<(ev: Event) => void>>();

    (globalThis as unknown as { document: unknown }).document = {
      documentElement: {
        setAttribute: vi.fn(),
        removeAttribute: vi.fn(),
      },
      createElement: () => createStubElement(),
    };
    (globalThis as unknown as { window: unknown }).window = {
      location: { search: "?window=panel&tab=memory" },
      addEventListener: vi.fn((type: string, fn: (ev: Event) => void) => {
        let set = winListeners.get(type);
        if (!set) {
          set = new Set();
          winListeners.set(type, set);
        }
        set.add(fn);
      }),
      removeEventListener: vi.fn((type: string, fn: (ev: Event) => void) => {
        winListeners.get(type)?.delete(fn);
      }),
    };

    try {
      expect(resolvePanelTab("?window=panel&tab=logs")).toBe("logs");
      expect(normalizePanelTab("invalid")).toBe("overview");

      const prefsDeferred = makeDeferred<DesktopPrefs>();
      const invokeSpy = vi.fn((command: string) => {
        if (command === "prefs_load") {
          return prefsDeferred.promise;
        }
        return Promise.resolve(undefined);
      });
      const listenSpy = vi.fn(async () => () => {});
      const ipc = new DesktopIpcClient({
        invoke: invokeSpy as IpcTransport["invoke"],
        listen: listenSpy as IpcTransport["listen"],
      });

      const abortController = new AbortController();
      const container = createStubElement() as unknown as HTMLElement;
      const mountPromise = mountPanelWindow(container, ipc, {
        initialTab: "memory",
        signal: abortController.signal,
      });

      await Promise.resolve();
      abortController.abort();
      prefsDeferred.resolve(createDefaultDesktopPrefs());

      const handle = await mountPromise;
      expect(handle.getController().isDisposed()).toBe(true);
      expect(listenSpy).not.toHaveBeenCalled();
      expect(invokeSpy).not.toHaveBeenCalledWith("bridge_get_state", undefined);
      expect(winListeners.get("muai:panel-tab")?.size ?? 0).toBe(0);

      handle.dispose();
    } finally {
      (globalThis as unknown as { document: unknown }).document = originalDoc;
      (globalThis as unknown as { window: unknown }).window = originalWin;
    }
  });

  it("handles muai:panel-tab switching and ignores late async responses after dispose()", async () => {
    const createStubElement = () => ({
      className: "",
      dataset: {} as Record<string, string>,
      style: {} as Record<string, string>,
      textContent: "",
      title: "",
      type: "",
      value: "",
      checked: false,
      disabled: false,
      classList: { add: vi.fn(), remove: vi.fn(), toggle: vi.fn() },
      setAttribute: vi.fn(),
      append: vi.fn(),
      replaceChildren: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    });

    const originalDoc = globalThis.document;
    const originalWin = globalThis.window;
    const winListeners = new Map<string, Set<(ev: Event) => void>>();

    (globalThis as unknown as { document: unknown }).document = {
      documentElement: { setAttribute: vi.fn(), removeAttribute: vi.fn() },
      createElement: () => createStubElement(),
    };
    (globalThis as unknown as { window: unknown }).window = {
      location: { search: "?window=panel&tab=overview" },
      addEventListener: vi.fn((type: string, fn: (ev: Event) => void) => {
        let set = winListeners.get(type);
        if (!set) {
          set = new Set();
          winListeners.set(type, set);
        }
        set.add(fn);
      }),
      removeEventListener: vi.fn((type: string, fn: (ev: Event) => void) => {
        winListeners.get(type)?.delete(fn);
      }),
    };

    try {
      const lateMemories = makeDeferred<{
        items: DesktopMemoryCandidateView[];
        count: number;
      }>();
      const base = createPanelHarness();
      const wrappedTransport: IpcTransport = {
        listen: base.transport.listen,
        invoke: vi.fn((command: string, args?: Record<string, unknown>) => {
          if (command === "bridge_list_pending_memories") {
            return lateMemories.promise as Promise<never>;
          }
          return base.transport.invoke(command as never, args);
        }) as IpcTransport["invoke"],
      };

      const ipc = new DesktopIpcClient(wrappedTransport);
      const container = createStubElement() as unknown as HTMLElement;
      const handle = await mountPanelWindow(container, ipc, {
        initialTab: "overview",
      });

      const ctrl = handle.getController();
      expect(ctrl.getState().activeTab).toBe("overview");

      // Simulate Rust `open_panel_internal` dispatching `muai:panel-tab`
      const tabHandlers = [...(winListeners.get("muai:panel-tab") ?? [])];
      expect(tabHandlers).toHaveLength(1);
      tabHandlers[0]({
        detail: { tab: "memory" },
      } as unknown as Event);
      expect(ctrl.getState().activeTab).toBe("memory");

      // Track notifications after dispose
      const postDisposeSpy = vi.fn();
      ctrl.subscribe(postDisposeSpy);
      postDisposeSpy.mockClear();

      handle.dispose();
      expect(winListeners.get("muai:panel-tab")?.size ?? 0).toBe(0);

      // Late async memory list resolves AFTER dispose -> MUST be ignored cleanly
      lateMemories.resolve({ items: [makeCandidate(999)], count: 1 });
      await Promise.resolve();
      await Promise.resolve();

      expect(postDisposeSpy).not.toHaveBeenCalled();
      expect(ctrl.getState().memories).toEqual([]);
    } finally {
      (globalThis as unknown as { document: unknown }).document = originalDoc;
      (globalThis as unknown as { window: unknown }).window = originalWin;
    }
  });

  it("isolates Token Budget & Model Config into dedicated models tab while keeping runtime keys in config tab", async () => {
    expect(normalizePanelTab("models")).toBe("models");
    expect(resolvePanelTab("?window=panel&tab=models")).toBe("models");

    interface MiniNode {
      className: string;
      dataset: Record<string, string>;
      style: Record<string, string>;
      textContent: string;
      title: string;
      type: string;
      value: string;
      checked: boolean;
      disabled: boolean;
      children: MiniNode[];
      classList: { add: ReturnType<typeof vi.fn>; remove: ReturnType<typeof vi.fn>; toggle: ReturnType<typeof vi.fn> };
      setAttribute: ReturnType<typeof vi.fn>;
      append: (...nodes: unknown[]) => void;
      replaceChildren: (...nodes: unknown[]) => void;
      addEventListener: ReturnType<typeof vi.fn>;
      removeEventListener: ReturnType<typeof vi.fn>;
    }

    const makeNode = (): MiniNode => {
      const node: MiniNode = {
        className: "",
        dataset: {},
        style: {},
        textContent: "",
        title: "",
        type: "",
        value: "",
        checked: false,
        disabled: false,
        children: [],
        classList: { add: vi.fn(), remove: vi.fn(), toggle: vi.fn() },
        setAttribute: vi.fn(),
        append: (...items: unknown[]) => {
          for (const item of items) {
            if (item && typeof item === "object") {
              node.children.push(item as MiniNode);
            }
          }
        },
        replaceChildren: (...items: unknown[]) => {
          node.children = [];
          for (const item of items) {
            if (item && typeof item === "object") {
              node.children.push(item as MiniNode);
            }
          }
        },
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
      };
      return node;
    };

    const originalDoc = globalThis.document;
    const originalWin = globalThis.window;
    try {
      (globalThis as unknown as { document: unknown }).document = {
        documentElement: { setAttribute: vi.fn(), removeAttribute: vi.fn() },
        createElement: () => makeNode(),
      };
      (globalThis as unknown as { window: unknown }).window = {
        location: { search: "?window=panel&tab=models" },
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
      };

      const harness = createPanelHarness({
        supervisorHandler: async (method) => {
          if (method === "status") {
            return {
              ok: true,
              result: {
                state: "RUNNING",
                pid: 1001,
                child_pid: 2002,
                crash_count: 0,
                pending_restart: false,
              },
            };
          }
          if (method === "config.get") {
            return {
              ok: true,
              result: { schema: SAMPLE_SCHEMA, values: SAMPLE_VALUES },
            };
          }
          return { ok: true, result: {} };
        },
      });

      const rootStub = makeNode();
      const handle = await mountPanelWindow(
        rootStub as unknown as HTMLElement,
        harness.ipc,
        { initialTab: "models" },
      );

      const collectText = (node: MiniNode): string =>
        [node.textContent, ...node.children.map(collectText)].join(" ");

      const modelsText = collectText(rootStub);
      expect(modelsText).toContain("当日 Token 预算门禁");
      expect(modelsText).toContain("模型通道健康与熔断");
      expect(modelsText).toContain("LLM_PROVIDER");
      expect(modelsText).toContain("GEMINI_API_KEY");
      expect(modelsText).not.toContain("NAPCAT_WS_URL");

      handle.setActiveTab("config");
      await Promise.resolve();
      await Promise.resolve();
      const configText = collectText(rootStub);
      expect(configText).toContain("NAPCAT_WS_URL");
      expect(configText).not.toContain("LLM_PROVIDER");
      expect(configText).not.toContain("GEMINI_API_KEY");

      handle.dispose();
    } finally {
      (globalThis as unknown as { document: unknown }).document = originalDoc;
      (globalThis as unknown as { window: unknown }).window = originalWin;
    }
  });

  it("renders read-only Turn Trace section in runtime tab with expand/collapse and live turn_traced WS refresh", async () => {
    const sampleTrace: TurnTraceItem = {
      trace_id: "tr_p6b_001",
      boot_id: "offline-preview-boot",
      seq: 7,
      started_at: 1798790400,
      session_kind: "owner_private",
      platform: "qq",
      scope_ref: "a1b2c3d4e5f60708",
      is_direct: true,
      is_followup: false,
      burst_count: 1,
      has_images: false,
      trigger_kind: "owner_dm",
      perceive_ms: 2.1,
      cognition_ms: 14.5,
      plan_ms: 3.2,
      model_ms: 210.0,
      delivery_ms: 8.4,
      total_ms: 238.2,
      sources: {
        deep_memories: { injected: true, count: 2, chars: 120, ids: [11, 22] },
        lore: { injected: true, count: 1, chars: 64 },
      },
      dedup_removed: 1,
      skill_name: "",
      web_search_reason: "no_search_intent",
      top_affects: [{ label: "偷乐", intensity: 0.65 }],
      affect_cue_id: "cue_joy_1",
      activity_mode: "活跃",
      mood_fast: 12.5,
      mood_slow: 68.0,
      energy: 88.0,
      thinking_level: "low",
      max_bubbles: 2,
      length_budget: "private_natural",
      allow_pass: false,
      dynamic_tail_chars: 410,
      within_cap: true,
      fixed_prefix_sha12: "662f619605f5",
      provider_slot: "primary",
      route_name: "gemini",
      fallback_used: false,
      tokens_in: 350,
      tokens_out: 48,
      tool_calls: [{ tool: "feed_bot", decision: "allowed" }],
      structured_failure: "",
      send_outcome: "SENT",
      bubbles: 1,
      sticker_sent: false,
      is_public_channel: false,
      privacy_check_ok: true,
      gate2_stripped: 0,
    };

    interface ClickableNode {
      tag: string;
      className: string;
      textContent: string;
      value: string;
      type: string;
      checked: boolean;
      disabled: boolean;
      style: Record<string, string>;
      dataset: Record<string, string>;
      children: ClickableNode[];
      listeners: Map<string, Array<(ev: unknown) => void>>;
      classList: { toggle: ReturnType<typeof vi.fn> };
      setAttribute: ReturnType<typeof vi.fn>;
      append: (...items: unknown[]) => void;
      replaceChildren: (...items: unknown[]) => void;
      addEventListener: (name: string, fn: (ev: unknown) => void) => void;
      removeEventListener: ReturnType<typeof vi.fn>;
    }
    const makeNode = (tag = "div"): ClickableNode => {
      const listeners = new Map<string, Array<(ev: unknown) => void>>();
      const node: ClickableNode = {
        tag,
        className: "",
        textContent: "",
        value: "",
        type: "",
        checked: false,
        disabled: false,
        style: {},
        dataset: {},
        children: [],
        listeners,
        classList: { toggle: vi.fn() },
        setAttribute: vi.fn(),
        append: (...items: unknown[]) => {
          for (const item of items) {
            if (item && typeof item === "object") {
              node.children.push(item as ClickableNode);
            }
          }
        },
        replaceChildren: (...items: unknown[]) => {
          node.children = [];
          for (const item of items) {
            if (item && typeof item === "object") {
              node.children.push(item as ClickableNode);
            }
          }
        },
        addEventListener: (name, fn) => {
          const arr = listeners.get(name) ?? [];
          arr.push(fn);
          listeners.set(name, arr);
        },
        removeEventListener: vi.fn(),
      };
      return node;
    };

    const originalDoc = globalThis.document;
    const originalWin = globalThis.window;
    let traceCalls = 0;
    let tracesList: TurnTraceItem[] = [sampleTrace];
    try {
      (globalThis as unknown as { document: unknown }).document = {
        documentElement: { setAttribute: vi.fn(), removeAttribute: vi.fn() },
        createElement: (tag: string) => makeNode(tag),
      };
      (globalThis as unknown as { window: unknown }).window = {
        location: { search: "?window=panel&tab=config" },
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
      };

      const harness = createPanelHarness({
        turnTracesHandler: async () => {
          traceCalls += 1;
          return { enabled: true, items: [...tracesList] };
        },
      });

      const rootStub = makeNode("root");
      const handle = await mountPanelWindow(
        rootStub as unknown as HTMLElement,
        harness.ipc,
        { initialTab: "config" },
      );

      const collectText = (node: ClickableNode): string =>
        [node.textContent, ...node.children.map(collectText)].join(" ");
      const findByClass = (
        node: ClickableNode,
        cls: string,
      ): ClickableNode | null => {
        if (node.className.split(/\s+/).includes(cls)) return node;
        for (const ch of node.children) {
          const found = findByClass(ch, cls);
          if (found) return found;
        }
        return null;
      };

      const initialText = collectText(rootStub);
      expect(initialText).toContain("单轮决策追踪");
      expect(initialText).toContain("#7");
      expect(initialText).toContain("主人私聊");
      expect(initialText).toContain("SENT");
      // Detail is collapsed by default
      expect(initialText).not.toContain("662f619605f5");

      // Click row to expand read-only detail
      const rowBtn = findByClass(rootStub, "trace-row-btn");
      expect(rowBtn).not.toBeNull();
      for (const fn of rowBtn!.listeners.get("click") ?? []) {
        fn({});
      }
      const expandedText = collectText(rootStub);
      expect(expandedText).toContain("662f619605f5");
      expect(expandedText).toContain("a1b2c3d4e5f60708");
      expect(expandedText).toContain("feed_bot:allowed");
      expect(expandedText).toContain("ID [11, 22]");

      // Click again to collapse
      const rowBtn2 = findByClass(rootStub, "trace-row-btn");
      for (const fn of rowBtn2!.listeners.get("click") ?? []) {
        fn({});
      }
      expect(collectText(rootStub)).not.toContain("662f619605f5");

      // Incoming turn_traced WS event triggers refresh while on runtime tab
      const callsBeforeWs = traceCalls;
      tracesList = [
        { ...sampleTrace, trace_id: "tr_p6b_002", seq: 8, send_outcome: "PASS" },
        sampleTrace,
      ];
      harness.emitEvent("desktop://bridge-event", {
        protocol_version: 1,
        boot_id: "offline-preview-boot",
        event_seq: 1,
        type: "turn_traced",
        ts: 1798790450,
        payload: {
          trace_id: "tr_p6b_002",
          session_kind: "group",
          send_outcome: "PASS",
          total_ms: 19.5,
        },
      });
      await new Promise((r) => setTimeout(r, 0));
      expect(traceCalls).toBeGreaterThan(callsBeforeWs);
      expect(collectText(rootStub)).toContain("#8");
      expect(collectText(rootStub)).toContain("PASS");

      handle.dispose();
    } finally {
      (globalThis as unknown as { document: unknown }).document = originalDoc;
      (globalThis as unknown as { window: unknown }).window = originalWin;
    }
  });
});
