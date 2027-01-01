import "./panel.css";
import {
  DesktopIpcClient,
  POMODORO_PRESETS,
  emitPetWindowCue,
  formatPomodoroClock,
  getPomodoroRemainingSec,
  isTauriRuntimeAvailable,
  loadPomodoroState,
  pausePomodoroState,
  resumePomodoroState,
  savePomodoroState,
  startPomodoroState,
  stopPomodoroState,
  subscribePomodoroState,
  tickPomodoroState,
  type PomodoroState,
  type UnlistenFn,
} from "../../bridge";
import type {
  SupervisorConfigSpec,
  SupervisorLogStreamFilter,
} from "../../bridge/supervisor_client";
import type {
  DesktopAffectItemView,
  DesktopDoctorCheckView,
  DesktopMemoryCandidateView,
  EdgeDockSide,
  MemoryConflictStatus,
  MemorySourceKind,
  PanelTab,
  ThemeMode,
} from "../../types";
import { applyDocumentTheme, isNightHour } from "../pet/pet_controller";
import {
  PanelController,
  normalizePanelTab,
  resolvePanelTab,
  type PanelBanner,
  type PanelState,
} from "./panel_controller";

export interface PanelWindowHandle {
  dispose(): void;
  setActiveTab(tab: PanelTab): void;
  getController(): PanelController;
}

export interface MountPanelOptions {
  initialTab?: PanelTab;
  signal?: AbortSignal;
  controller?: PanelController;
}

const TAB_DEFINITIONS: readonly { id: PanelTab; label: string }[] = [
  { id: "interact", label: "互动" },
  { id: "overview", label: "心情" },
  { id: "memory", label: "记忆" },
  { id: "models", label: "模型" },
  { id: "config", label: "运行" },
  { id: "settings", label: "设置" },
];

const QUICK_FEED_ITEMS: readonly { name: string; tag: string }[] = [
  { name: "小鱼干", tag: "+饱食 · 经典" },
  { name: "小零食", tag: "+心情 · 解馋" },
  { name: "抹茶甜点", tag: "+精力 · 提神" },
  { name: "星光饼干", tag: "+全项 · 稀有" },
];

const MODEL_CONFIG_KEYS = new Set<string>([
  "LLM_PROVIDER",
  "GEMINI_API_KEY",
  "GEMINI_MODEL",
]);

const CONFIG_KEY_LABELS: Readonly<Record<string, string>> = {
  NAPCAT_WS_URL: "NapCat WebSocket 地址",
  NAPCAT_ACCESS_TOKEN: "NapCat 访问令牌",
  LLM_PROVIDER: "模型服务提供方",
  GEMINI_API_KEY: "主力模型 API 密钥",
  GEMINI_MODEL: "主力模型名称",
  ENABLE_BILIBILI_ADAPTER: "启用 B 站适配器",
  BILI_DRY_RUN: "B 站仅演练模式（Dry Run）",
  GROUP_COOLDOWN_SECONDS: "群聊回复冷却（秒）",
  DIRECT_COOLDOWN_SECONDS: "私聊回复冷却（秒）",
  MESSAGE_DEBOUNCE_SECONDS: "消息防抖聚合窗口（秒）",
  ENABLE_SATIETY: "启用饱食度机制",
  SATIETY_DECAY_PER_HOUR: "每小时饱食度衰减",
  DIRECT_LISTEN_WINDOW_SECONDS: "私聊持续聆听窗口（秒）",
  ENABLE_INTERACTION_TELEMETRY: "启用脱敏交互遥测",
  TELEMETRY_TTL_DAYS: "遥测保留天数",
};

const SOURCE_KIND_LABELS: Readonly<Record<MemorySourceKind, string>> = {
  user_explicit: "主人明示",
  inferred: "对话归纳",
  summary: "摘要提炼",
  external_media: "外部媒体",
};

const CONFLICT_STATUS_LABELS: Readonly<Record<MemoryConflictStatus, string>> = {
  none: "无冲突",
  potential_conflict: "潜在冲突",
  superseded: "已被新事实覆盖",
};

const POLARITY_LABELS: Readonly<Record<string, string>> = {
  positive: "正向",
  negative: "负向",
  mixed: "复合",
  neutral: "平稳",
};

const STAGE_LABELS: Readonly<Record<string, string>> = {
  rising: "升温中",
  peak: "峰值",
  active: "活跃中",
  cooling: "缓和中",
  lingering: "余韵",
  fading: "消退中",
};

function formatDurationSeconds(rawSec: number | null | undefined): string {
  if (typeof rawSec !== "number" || !Number.isFinite(rawSec) || rawSec <= 0) {
    return "即将结束";
  }
  const total = Math.round(rawSec);
  if (total < 60) {
    return `${total} 秒`;
  }
  const mins = Math.floor(total / 60);
  const secs = total % 60;
  if (mins < 60) {
    return secs > 0 ? `${mins} 分 ${secs} 秒` : `${mins} 分钟`;
  }
  const hours = Math.floor(mins / 60);
  const remMins = mins % 60;
  return remMins > 0 ? `${hours} 小时 ${remMins} 分` : `${hours} 小时`;
}

function formatTtlUntil(expiresAtSec: number | null): string {
  if (expiresAtSec === null || !Number.isFinite(expiresAtSec)) {
    return "长期有效";
  }
  const nowSec = Math.floor(Date.now() / 1000);
  const diff = expiresAtSec - nowSec;
  if (diff <= 0) {
    return "已到期";
  }
  return `剩余 ${formatDurationSeconds(diff)}`;
}

function formatUnixTimestamp(tsSec: number | null | undefined): string {
  if (typeof tsSec !== "number" || !Number.isFinite(tsSec) || tsSec <= 0) {
    return "—";
  }
  const d = new Date(tsSec * 1000);
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

function createEl<K extends keyof HTMLElementTagNameMap>(
  tag: K,
  className?: string,
  text?: string,
): HTMLElementTagNameMap[K] {
  const el = document.createElement(tag);
  if (className) {
    el.className = className;
  }
  if (text !== undefined) {
    el.textContent = text;
  }
  return el;
}

function createPill(
  text: string,
  variant?: "success" | "warn" | "danger" | "info",
): HTMLSpanElement {
  const cls = variant ? `panel-pill panel-pill--${variant}` : "panel-pill";
  return createEl("span", cls, text);
}

function createBanner(banner: PanelBanner): HTMLDivElement {
  const el = createEl("div", `panel-banner panel-banner--${banner.tone}`);
  el.setAttribute("role", "status");
  el.append(createEl("span", undefined, banner.text));
  return el;
}

function createKvRow(label: string, value: string): HTMLDivElement {
  const row = createEl("div", "kv-row");
  row.append(
    createEl("span", "kv-label", label),
    createEl("span", "kv-value", value),
  );
  return row;
}

function createMeter(
  label: string,
  value: number,
  max = 100,
  displayText?: string,
  fillVariant?: "success" | "warn" | "danger",
): HTMLDivElement {
  const safeVal = Number.isFinite(value) ? value : 0;
  const pct = max > 0 ? Math.max(0, Math.min(100, (safeVal / max) * 100)) : 0;
  const row = createEl("div", "vital-meter-row");
  const head = createEl("div", "vital-meter-head");
  head.append(
    createEl("span", "kv-label", label),
    createEl("span", "kv-value", displayText ?? `${Math.round(safeVal)} / ${max}`),
  );
  const track = createEl("div", "vital-meter-track");
  const fill = createEl(
    "div",
    fillVariant ? `vital-meter-fill vital-meter-fill--${fillVariant}` : "vital-meter-fill",
  );
  fill.style.width = `${pct.toFixed(1)}%`;
  track.append(fill);
  row.append(head, track);
  return row;
}

function computeTabRenderKey(state: PanelState): string {
  switch (state.activeTab) {
    case "interact":
      return JSON.stringify([
        "interact",
        state.sync.connected,
        state.sync.resyncing,
        state.sync.lastError,
        state.sync.snapshot?.activity_mode,
        state.sync.snapshot?.levels,
      ]);
    case "overview":
      return JSON.stringify([
        "overview",
        state.sync.connected,
        state.sync.resyncing,
        state.sync.lastError,
        state.sync.snapshot,
      ]);
    case "models":
      return JSON.stringify([
        "models",
        state.sync.connected,
        state.sync.resyncing,
        state.sync.lastError,
        state.sync.snapshot?.token_budget,
        state.sync.snapshot?.provider_health,
        state.supervisorStatus,
        state.supervisorError,
        state.supervisorBusy,
        state.configSchema,
        state.configValues,
        state.configFieldErrors,
        state.configLoading,
        state.configSaving,
        state.configBanner,
        state.configNeedsRestartHint,
      ]);
    case "memory":
      return JSON.stringify([
        "memory",
        state.sync.connected,
        state.memories,
        state.memoriesLoading,
        state.memoriesError,
        state.memoryBanner,
        state.memoryInFlightIds,
      ]);
    case "config":
      return JSON.stringify([
        "config",
        state.supervisorStatus,
        state.supervisorError,
        state.supervisorBusy,
        state.supervisorBanner,
        state.configSchema,
        state.configValues,
        state.configFieldErrors,
        state.configLoading,
        state.configSaving,
        state.configBanner,
        state.configNeedsRestartHint,
        state.logs,
        state.logsLoading,
        state.logsError,
        state.logStreamFilter,
        state.logAutoPoll,
        state.doctorSummary,
        state.doctorLoading,
        state.doctorError,
      ]);
    case "logs":
      return JSON.stringify([
        "logs",
        state.logs,
        state.logsLoading,
        state.logsError,
        state.logStreamFilter,
        state.logAutoPoll,
        state.doctorSummary,
        state.doctorLoading,
        state.doctorError,
      ]);
    case "settings":
      return JSON.stringify([
        "settings",
        state.prefs,
        state.availablePacks,
        state.powerState,
        state.settingsSaving,
        state.settingsBanner,
      ]);
  }
}

export async function mountPanelWindow(
  container: HTMLElement,
  ipc: DesktopIpcClient = new DesktopIpcClient(),
  options: MountPanelOptions = {},
): Promise<PanelWindowHandle> {
  const initialTab = options.initialTab ?? resolvePanelTab();
  const signal = options.signal;
  const controller =
    options.controller ?? new PanelController(ipc, { initialTab, signal });

  let disposed = false;
  let unsubController: UnlistenFn | null = null;
  let unsubPomo: UnlistenFn | null = null;
  let nightTimer: ReturnType<typeof setInterval> | null = null;
  let pomoRefreshTimer: ReturnType<typeof setInterval> | null = null;
  let lastMainRenderKey = "";
  let lastObservedTab: PanelTab | null = null;
  let pomoState: PomodoroState = loadPomodoroState();
  let pomoCardHost: HTMLElement | null = null;

  const isDisposed = (): boolean =>
    disposed || Boolean(signal?.aborted) || controller.isDisposed();

  // ==================== Root Shell (Frameless Hakimi-Style Crystal Glass Card) ====================

  async function runHostWindowAction(
    action: "hide" | "minimize" | "startDragging",
  ): Promise<void> {
    if (!isTauriRuntimeAvailable()) {
      return;
    }
    try {
      const { getCurrentWindow } = await import("@tauri-apps/api/window");
      const win = getCurrentWindow();
      if (action === "hide") {
        await win.hide();
      } else if (action === "minimize") {
        await win.minimize();
      } else {
        await win.startDragging();
      }
    } catch {
      // Safe no-op outside Tauri host.
    }
  }

  async function hidePanelReliable(): Promise<void> {
    try {
      // Primary: explicit Rust host command (never silently swallowed by frontend window capability).
      await ipc.windowClosePopover();
      return;
    } catch {
      // Fallback for non-Tauri / older hosts.
    }
    await runHostWindowAction("hide");
  }

  const frame = createEl("div", "panel-frame");
  const shell = createEl("div", "panel-shell");

  // Click on outer transparent shadow margin closes the floating panel like Hakimi Quick Panel.
  frame.addEventListener("pointerdown", (ev) => {
    if (!isDisposed() && ev.target === frame) {
      void hidePanelReliable();
    }
  });

  // Hakimi cursor-tracking specular glass highlight (--gh-mx / --gh-my).
  shell.addEventListener("pointermove", (ev) => {
    if (isDisposed()) {
      return;
    }
    const rect = shell.getBoundingClientRect();
    shell.style.setProperty("--gh-mx", `${Math.round(ev.clientX - rect.left)}px`);
    shell.style.setProperty("--gh-my", `${Math.round(ev.clientY - rect.top)}px`);
  });
  shell.addEventListener("pointerleave", () => {
    shell.style.setProperty("--gh-mx", "-999px");
    shell.style.setProperty("--gh-my", "-999px");
  });

  const titlebar = createEl("header", "panel-titlebar");
  const brandRow = createEl("div", "panel-brand-row");
  brandRow.append(createEl("div", "panel-brand-mark", "✦"));
  const brandTitles = createEl("div", "panel-brand-titles");
  brandTitles.append(
    createEl("h1", "panel-brand-title", "MUAI 控制中心"),
    createEl("span", "panel-brand-sub", "Star-Orbit Companion"),
  );
  brandRow.append(brandTitles);

  const connPill = createEl("div", "panel-conn-pill is-offline");
  const connDot = createEl("span", "panel-conn-dot");
  const connLabel = createEl("span", undefined, "等待桥接连接");
  connPill.append(connDot, connLabel);

  const titleLeft = createEl("div", "panel-titlebar-left");
  titleLeft.append(brandRow, connPill);

  const titleActions = createEl("div", "panel-titlebar-actions");
  const closeBtn = createEl("button", "panel-win-btn panel-win-btn--close", "×");
  closeBtn.type = "button";
  closeBtn.title = "关闭控制中心（不停止后台核心 · Esc）";
  closeBtn.addEventListener("click", (ev) => {
    ev.stopPropagation();
    if (!isDisposed()) {
      void hidePanelReliable();
    }
  });
  titleActions.append(closeBtn);

  titlebar.append(titleLeft, titleActions);
  titlebar.addEventListener("pointerdown", (ev) => {
    if (isDisposed() || ev.button !== 0) {
      return;
    }
    const target = ev.target as HTMLElement | null;
    if (target && typeof target.closest === "function" && target.closest("button")) {
      return;
    }
    void runHostWindowAction("startDragging");
  });

  const navWrap = createEl("div", "panel-nav-wrap");
  const nav = createEl("nav", "panel-nav");
  nav.setAttribute("aria-label", "控制中心视图导航");
  const navButtons = new Map<PanelTab, HTMLButtonElement>();
  const navBadges = new Map<PanelTab, HTMLSpanElement>();

  for (const item of TAB_DEFINITIONS) {
    const btn = createEl("button", "panel-nav-btn");
    btn.type = "button";
    btn.append(createEl("span", undefined, item.label));
    const badge = createEl("span", "panel-nav-badge");
    badge.style.display = "none";
    btn.append(badge);
    btn.addEventListener("click", () => {
      if (!isDisposed()) {
        controller.setActiveTab(item.id);
      }
    });
    navButtons.set(item.id, btn);
    navBadges.set(item.id, badge);
    nav.append(btn);
  }
  navWrap.append(nav);

  const main = createEl("main", "panel-main");

  const footerNote = createEl(
    "footer",
    "panel-footer",
    "右键桌宠或按 Esc 收起 · 回复直接显示在桌宠头顶",
  );

  shell.append(titlebar, navWrap, main, footerNote);
  frame.append(shell);
  container.replaceChildren(frame);

  function syncTheme(state: PanelState): void {
    if (isDisposed()) {
      return;
    }
    const nightDim = state.prefs.night_dim_enabled && isNightHour();
    applyDocumentTheme(state.prefs.theme_mode, nightDim);
    shell.dataset.nightDim = String(nightDim);
  }

  function renderSidebar(state: PanelState): void {
    connPill.classList.toggle("is-online", state.sync.connected);
    connPill.classList.toggle("is-offline", !state.sync.connected);
    connLabel.textContent = state.sync.connected
      ? "核心桥接在线"
      : state.sync.resyncing
        ? "正在同步核心…"
        : "核心桥接未连接";

    for (const [tabId, btn] of navButtons.entries()) {
      const isActive =
        tabId === state.activeTab ||
        (tabId === "config" && state.activeTab === "logs");
      btn.classList.toggle("is-active", isActive);
    }

    const modelsBadge = navBadges.get("models");
    if (modelsBadge) {
      const ph = state.sync.snapshot?.provider_health;
      const budget = state.sync.snapshot?.token_budget;
      const used = Number(budget?.used_tokens ?? 0);
      const limit = Number(budget?.daily_limit ?? 0);
      const ratio =
        typeof budget?.utilization_ratio === "number" &&
        Number.isFinite(budget.utilization_ratio)
          ? budget.utilization_ratio
          : limit > 0
            ? used / limit
            : 0;
      if (ph?.any_circuit_open) {
        modelsBadge.style.display = "inline-grid";
        modelsBadge.textContent = "熔断";
        modelsBadge.className = "panel-nav-badge panel-nav-badge--danger";
      } else if (ratio >= 0.9) {
        modelsBadge.style.display = "inline-grid";
        modelsBadge.textContent = `${Math.round(ratio * 100)}%`;
        modelsBadge.className = "panel-nav-badge";
      } else {
        modelsBadge.style.display = "none";
      }
    }

    const memoryBadge = navBadges.get("memory");
    if (memoryBadge) {
      const pendingCount = state.sync.snapshot?.pending_approval_count ?? state.memories.length;
      if (pendingCount > 0) {
        memoryBadge.style.display = "inline-grid";
        memoryBadge.textContent = String(pendingCount);
        memoryBadge.className = "panel-nav-badge";
      } else {
        memoryBadge.style.display = "none";
      }
    }

    const configBadge = navBadges.get("config");
    if (configBadge) {
      if (state.supervisorStatus?.state === "FAILED") {
        configBadge.style.display = "inline-grid";
        configBadge.textContent = "!";
        configBadge.className = "panel-nav-badge panel-nav-badge--danger";
      } else if (state.configNeedsRestartHint || state.supervisorStatus?.pending_restart) {
        configBadge.style.display = "inline-grid";
        configBadge.textContent = "重启";
        configBadge.className = "panel-nav-badge";
      } else {
        configBadge.style.display = "none";
      }
    }
  }

  // ==================== Tab 1: Interact (Quick Chat & Feed) ====================

  let quickChatBusy = false;
  let quickFeedBusy = false;
  let quickInteractStatus = "输入消息按 Enter 发送，回复直接显示在桌宠头顶";

  function renderInteractTab(state: PanelState): void {
    const snap = state.sync.snapshot;
    if (!state.sync.connected) {
      main.append(
        createBanner({
          tone: "warn",
          text: state.sync.lastError
            ? `桥接未连接（${state.sync.lastError}）`
            : "桥接未连接，等待核心进程自动重连…",
        }),
      );
    }

    const interactCard = createEl("section", "panel-card");
    const interactHead = createEl("div", "panel-card-head");
    interactHead.append(
      createEl("h3", "panel-card-title", "轻私聊"),
      createPill(snap ? `${snap.activity_mode} · 心情 ${Math.round(snap.levels.mood)}` : "等待同步", "info"),
    );

    const chatForm = createEl("form", "qp-chat-form");
    const chatInput = createEl("input", "qp-chat-input");
    chatInput.type = "text";
    chatInput.maxLength = 2000;
    chatInput.placeholder = "跟暮暮聊两句… (Enter 发送)";
    chatInput.disabled = quickChatBusy || !state.sync.connected;

    const sendBtn = createEl(
      "button",
      "panel-btn panel-btn--primary",
      quickChatBusy ? "…" : "发送",
    );
    sendBtn.type = "submit";
    sendBtn.disabled = quickChatBusy || !state.sync.connected;

    const statusHint = createEl("div", "qp-chat-hint", quickInteractStatus);

    chatForm.addEventListener("submit", (ev) => {
      ev.preventDefault();
      if (isDisposed() || quickChatBusy) {
        return;
      }
      const text = chatInput.value.trim();
      if (!text) {
        return;
      }
      quickChatBusy = true;
      chatInput.disabled = true;
      sendBtn.disabled = true;
      sendBtn.textContent = "…";
      statusHint.textContent = "已发送，回复即将浮现在桌宠头顶…";
      emitPetWindowCue({ kind: "chat_keyword", text });
      void ipc
        .bridgeSendChat(text)
        .then((res) => {
          if (isDisposed()) {
            return;
          }
          chatInput.value = "";
          quickInteractStatus =
            res.ok && res.reply_text
              ? "已回复（已显示在桌宠头顶气泡）"
              : res.send_status === "sent"
                ? "消息已送达"
                : `发送状态：${res.send_status}`;
          statusHint.textContent = quickInteractStatus;
        })
        .catch(() => {
          if (!isDisposed()) {
            quickInteractStatus = "发送失败，请确认核心桥接在线";
            statusHint.textContent = quickInteractStatus;
          }
        })
        .finally(() => {
          quickChatBusy = false;
          if (!isDisposed()) {
            chatInput.disabled = !controller.getState().sync.connected;
            sendBtn.disabled = !controller.getState().sync.connected;
            sendBtn.textContent = "发送";
          }
        });
    });
    chatForm.append(chatInput, sendBtn);
    interactCard.append(interactHead, chatForm, statusHint);
    main.append(interactCard);

    const feedCard = createEl("section", "panel-card");
    const feedHead = createEl("div", "panel-card-head");
    const feedHeadRight = createEl("div", "panel-actions-row");
    const randomPlayBtn = createEl("button", "panel-btn", "随机玩一个");
    randomPlayBtn.type = "button";
    randomPlayBtn.title = "0-Token 随机表演一个小玩意动作";
    randomPlayBtn.addEventListener("click", () => {
      if (isDisposed()) {
        return;
      }
      emitPetWindowCue({ kind: "random_play" });
      quickInteractStatus = "已让暮暮随机表演一个小玩意动作~";
      statusHint.textContent = quickInteractStatus;
    });
    feedHeadRight.append(
      randomPlayBtn,
      createPill(snap ? `饱食 ${Math.round(snap.levels.satiety)}` : "饱食 —", "success"),
    );
    feedHead.append(
      createEl("h3", "panel-card-title", "快捷投喂"),
      feedHeadRight,
    );
    const supplyGrid = createEl("div", "qp-supply-grid");
    for (const item of QUICK_FEED_ITEMS) {
      const btn = createEl("button", "qp-sup-btn");
      btn.type = "button";
      btn.disabled = quickFeedBusy || !state.sync.connected;
      btn.append(
        createEl("span", undefined, item.name),
        createEl("span", "qp-sup-tag", item.tag),
      );
      btn.addEventListener("click", () => {
        if (isDisposed() || quickFeedBusy) {
          return;
        }
        quickFeedBusy = true;
        btn.disabled = true;
        statusHint.textContent = `正在投喂「${item.name}」…`;
        void ipc
          .bridgeFeedPet(item.name)
          .then((res) => {
            if (isDisposed()) {
              return;
            }
            quickInteractStatus = res.accepted
              ? `投喂「${item.name}」成功 · 饱食 ${Math.round(res.satiety_after)} (${res.satiety_label})`
              : res.rejected_reason
                ? `暂时吃不下：${res.rejected_reason}`
                : `已投喂「${item.name}」`;
            statusHint.textContent = quickInteractStatus;
            emitPetWindowCue({
              kind: "feed_feedback",
              accepted: res.accepted,
              food_name: item.name,
              action_hint: res.action_hint,
            });
          })
          .catch(() => {
            if (!isDisposed()) {
              quickInteractStatus = "投喂请求失败，请检查桥接状态";
              statusHint.textContent = quickInteractStatus;
            }
          })
          .finally(() => {
            quickFeedBusy = false;
            if (!isDisposed()) {
              btn.disabled = !controller.getState().sync.connected;
            }
          });
      });
      supplyGrid.append(btn);
    }
    feedCard.append(feedHead, supplyGrid);
    main.append(feedCard);

    // Compact 0-Token Pomodoro Card (updates locally without stealing chat input focus)
    const pomoCard = createEl("section", "panel-card");
    pomoCardHost = pomoCard;
    renderPomodoroCardBody(pomoCard);
    main.append(pomoCard);
  }

  function renderPomodoroCardBody(card: HTMLElement): void {
    const nowMs = Date.now();
    const remSec = getPomodoroRemainingSec(pomoState, nowMs);
    const isRunning = pomoState.status === "running";
    const isPaused = pomoState.status === "paused";
    const isCompleted = pomoState.status === "completed";

    const head = createEl("div", "panel-card-head");
    const statusLabel = isRunning
      ? `${pomoState.label || "专注"}中 · ${formatPomodoroClock(remSec)}`
      : isPaused
        ? `已暂停 · ${formatPomodoroClock(remSec)}`
        : isCompleted
          ? "本轮已完成"
          : "0-Token 本地计时";
    const statusVariant = isRunning
      ? pomoState.kind === "break"
        ? "success"
        : "info"
      : isPaused
        ? "warn"
        : isCompleted
          ? "success"
          : undefined;
    head.append(
      createEl("h3", "panel-card-title", "番茄钟"),
      createPill(statusLabel, statusVariant),
    );

    if (isRunning || isPaused) {
      const activeBox = createEl("div", "qp-pomo-active");
      const clockRow = createEl("div", "qp-pomo-clock-row");
      const clock = createEl("span", "qp-pomo-clock", formatPomodoroClock(remSec));
      const controls = createEl("div", "panel-actions-row");

      const toggleBtn = createEl(
        "button",
        "panel-btn panel-btn--primary",
        isRunning ? "暂停" : "继续",
      );
      toggleBtn.type = "button";
      toggleBtn.addEventListener("click", () => {
        if (isDisposed()) {
          return;
        }
        const next = isRunning
          ? pausePomodoroState(pomoState)
          : resumePomodoroState(pomoState);
        pomoState = next;
        savePomodoroState(next);
        renderPomodoroCardBody(card);
      });

      const stopBtn = createEl("button", "panel-btn", "停止");
      stopBtn.type = "button";
      stopBtn.addEventListener("click", () => {
        if (isDisposed()) {
          return;
        }
        const next = stopPomodoroState();
        pomoState = next;
        savePomodoroState(next);
        renderPomodoroCardBody(card);
      });

      controls.append(toggleBtn, stopBtn);
      clockRow.append(clock, controls);

      const elapsed = Math.max(0, pomoState.durationSec - remSec);
      const meter = createMeter(
        pomoState.kind === "break" ? "休息进度" : "专注进度",
        elapsed,
        Math.max(1, pomoState.durationSec),
        `${Math.round((elapsed / Math.max(1, pomoState.durationSec)) * 100)}%`,
        pomoState.kind === "break" ? "success" : undefined,
      );
      activeBox.append(clockRow, meter);
      card.replaceChildren(head, activeBox);
      return;
    }

    const bodyNodes: HTMLElement[] = [head];
    if (isCompleted && pomoState.kind === "focus") {
      const doneRow = createEl("div", "panel-actions-row");
      const breakPreset = POMODORO_PRESETS.find((p) => p.kind === "break");
      if (breakPreset) {
        const quickBreakBtn = createEl(
          "button",
          "panel-btn panel-btn--success",
          "一键开启 5m 休息",
        );
        quickBreakBtn.type = "button";
        quickBreakBtn.addEventListener("click", () => {
          if (isDisposed()) {
            return;
          }
          const next = startPomodoroState(breakPreset);
          pomoState = next;
          savePomodoroState(next);
          renderPomodoroCardBody(card);
        });
        doneRow.append(quickBreakBtn);
        bodyNodes.push(doneRow);
      }
    }

    const presetGrid = createEl("div", "qp-pomo-presets");
    for (const preset of POMODORO_PRESETS) {
      const btn = createEl("button", "qp-sup-btn");
      btn.type = "button";
      btn.append(
        createEl("span", undefined, preset.label),
        createEl("span", "qp-sup-tag", preset.kind === "break" ? "放松" : "专注"),
      );
      btn.addEventListener("click", () => {
        if (isDisposed()) {
          return;
        }
        const next = startPomodoroState(preset);
        pomoState = next;
        savePomodoroState(next);
        renderPomodoroCardBody(card);
      });
      presetGrid.append(btn);
    }
    bodyNodes.push(presetGrid);
    card.replaceChildren(...bodyNodes);
  }

  // ==================== Tab 2: Overview / Mood (Vitals & 8-dim Affect) ====================

  function renderOverviewTab(state: PanelState): void {
    const header = createEl("div", "panel-header");
    const titles = createEl("div");
    titles.append(
      createEl("h2", undefined, "心情与体征透视"),
      createEl(
        "p",
        "panel-header-desc",
        "综合/瞬时/基线心情、生理水位、8 维活跃情绪归因与苏醒体感。",
      ),
    );
    const actions = createEl("div", "panel-actions-row");
    const resyncBtn = createEl(
      "button",
      "panel-btn panel-btn--primary",
      state.sync.resyncing ? "同步中…" : "同步",
    );
    resyncBtn.type = "button";
    resyncBtn.disabled = state.sync.resyncing;
    resyncBtn.addEventListener("click", () => {
      if (!isDisposed()) {
        void controller.manualResync();
      }
    });
    actions.append(resyncBtn);
    header.append(titles, actions);
    main.append(header);

    if (!state.sync.connected) {
      main.append(
        createBanner({
          tone: "warn",
          text: state.sync.lastError
            ? `桌面桥接当前未连接（${state.sync.lastError}）。可检查核心进程状态或点击手动同步重试。`
            : "桌面桥接当前未连接，正在等待核心进程启动并自动重连。",
        }),
      );
    }

    const snap = state.sync.snapshot;
    if (!snap) {
      main.append(
        createEl(
          "div",
          "panel-empty",
          "尚未收到生命体状态快照。请确认核心已启动后点击「手动同步快照」。",
        ),
      );
      return;
    }

    const topGrid = createEl("div", "panel-grid-2");

    // Vitals & Mood Breakdown card
    const vitalsCard = createEl("section", "panel-card");
    const vitalsHead = createEl("div", "panel-card-head");
    vitalsHead.append(
      createEl("h3", "panel-card-title", "当前活动态与各项心情水位"),
      createPill(
        `活动态：${snap.activity_mode}`,
        snap.micro_state.is_sleeping ? "info" : "success",
      ),
    );
    const meters = createEl("div", "vital-meter-list");
    const moodFastNorm = Math.max(0, Math.min(100, 50 + (Number(snap.levels.mood_fast) || 0)));
    const moodSlowVal = Number(snap.levels.mood_slow ?? snap.levels.mood ?? 50);
    meters.append(
      createMeter("综合心情 (Mood)", snap.levels.mood, 100),
      createMeter(
        "瞬时波动 (Mood Fast)",
        moodFastNorm,
        100,
        `${snap.levels.mood_fast >= 0 ? "+" : ""}${Math.round(snap.levels.mood_fast)}`,
        snap.levels.mood_fast < -5 ? "warn" : "success",
      ),
      createMeter("长期心境基线 (Mood Slow)", moodSlowVal, 100),
      createMeter("精力值 (Energy)", snap.levels.energy, 100),
      createMeter("饱食度 (Satiety)", snap.levels.satiety, 100, undefined, "success"),
      createMeter("社交电量 (Social)", snap.levels.social_battery, 100, undefined, "warn"),
    );
    const subKv = createEl("div", "kv-list");
    subKv.append(
      createKvRow("当前姿态提示", snap.micro_state.pose_hint || "idle"),
      createKvRow("最近快照时间", formatUnixTimestamp(snap.updated_at)),
    );
    vitalsCard.append(vitalsHead, meters, subKv);

    // 8-dim Affect card (always renders all 8 dimensions: active with intensity % + idle at 0%)
    const affectCard = createEl("section", "panel-card");
    const affectHead = createEl("div", "panel-card-head");
    const activeCount = snap.affect.active_items.length;
    affectHead.append(
      createEl("h3", "panel-card-title", `8 维情绪实时强度（活跃 ${activeCount}/8）`),
      createPill(
        `主导极性：${POLARITY_LABELS[snap.affect.dominant_polarity] ?? snap.affect.dominant_polarity}`,
        snap.affect.dominant_polarity === "negative"
          ? "danger"
          : snap.affect.dominant_polarity === "positive"
            ? "success"
            : "info",
      ),
    );

    const activeByFlavor = new Map<string, DesktopAffectItemView>();
    for (const item of snap.affect.active_items) {
      activeByFlavor.set(item.flavor_id, item);
    }

    const grid8 = createEl("div", "affect-grid-8");
    const ALL_EIGHT_FLAVORS: ReadonlyArray<{
      id: DesktopAffectItemView["flavor_id"];
      label: string;
      polarity: "positive" | "negative";
    }> = [
      { id: "joy_smug", label: "开心得意", polarity: "positive" },
      { id: "warm_cozy", label: "温暖安心", polarity: "positive" },
      { id: "flustered", label: "害羞慌张", polarity: "positive" },
      { id: "excited", label: "兴奋雀跃", polarity: "positive" },
      { id: "hurt_chain", label: "委屈受伤", polarity: "negative" },
      { id: "angry", label: "生气恼火", polarity: "negative" },
      { id: "worried", label: "担心焦虑", polarity: "negative" },
      { id: "down_guilty", label: "低落愧疚", polarity: "negative" },
    ];
    for (const def of ALL_EIGHT_FLAVORS) {
      grid8.append(renderAffectTile(def, activeByFlavor.get(def.id) ?? null));
    }
    affectCard.append(affectHead, grid8);

    const affectFoot = createEl("div", "kv-list");
    affectFoot.append(
      createKvRow("上轮对话平稳收束", snap.affect.last_turn_closed_cleanly ? "是" : "否"),
      createKvRow("检测到离线空档", snap.affect.offline_gap_detected ? "是" : "否"),
      createKvRow("待审批活体记忆", `${snap.pending_approval_count} 项`),
    );
    affectCard.append(affectFoot);

    topGrid.append(vitalsCard, affectCard);
    main.append(topGrid);

    // Wake State card
    const wakeCard = createEl("section", "panel-card");
    const wakeHead = createEl("div", "panel-card-head");
    wakeHead.append(
      createEl("h3", "panel-card-title", "苏醒体感与节律"),
      createPill(
        snap.wake_state.is_awake_recently ? "刚苏醒" : "常规节律",
        snap.wake_state.is_awake_recently ? "warn" : "info",
      ),
    );
    const wakeGrid = createEl("div", "panel-grid-2");
    const wakeKvLeft = createEl("div", "kv-list");
    wakeKvLeft.append(
      createKvRow("近期苏醒标记", snap.wake_state.is_awake_recently ? "是" : "否"),
      createKvRow("离线空档感知", snap.wake_state.offline_gap_detected ? "已检测到" : "无"),
    );
    const wakeKvRight = createEl("div", "kv-list");
    wakeKvRight.append(
      createKvRow(
        "苏醒提示",
        snap.wake_state.wake_hint ? String(snap.wake_state.wake_hint) : "暂无特殊提示",
      ),
      createKvRow("苏醒代次", String(snap.wake_state.wake_generation ?? 0)),
    );
    wakeGrid.append(wakeKvLeft, wakeKvRight);
    wakeCard.append(wakeHead, wakeGrid);
    main.append(wakeCard);
  }

  // ==================== Tab 2: Models & Token Budget ====================

  function renderModelsTab(state: PanelState): void {
    const header = createEl("div", "panel-header");
    const titles = createEl("div");
    titles.append(
      createEl("h2", undefined, "模型配置与 Token 预算"),
      createEl(
        "p",
        "panel-header-desc",
        "独立查看当日 Token 日预算消耗、模型网关健康度与熔断状态，并安全管理主力模型与密钥配置。",
      ),
    );
    const actions = createEl("div", "panel-actions-row");
    const refreshBtn = createEl(
      "button",
      "panel-btn panel-btn--primary",
      state.configLoading || state.sync.resyncing ? "刷新中…" : "刷新预算与模型配置",
    );
    refreshBtn.type = "button";
    refreshBtn.disabled = state.configLoading || state.sync.resyncing;
    refreshBtn.addEventListener("click", () => {
      if (!isDisposed()) {
        void Promise.all([
          controller.manualResync(),
          controller.refreshConfigAndStatus(),
        ]);
      }
    });
    actions.append(refreshBtn);
    header.append(titles, actions);
    main.append(header);

    const snap = state.sync.snapshot;
    const topGrid = createEl("div", "panel-grid-2");

    // Token Budget Card
    const budgetCard = createEl("section", "panel-card");
    budgetCard.style.cursor = "pointer";
    budgetCard.title = "点击让桌宠播报当前预算状态";
    const budget = snap?.token_budget;
    const used = Number(budget?.used_tokens ?? 0);
    const reserved = Number(budget?.reserved_tokens ?? 0);
    const ownerReserve = Number(budget?.owner_reserve ?? 0);
    const limit = Number(budget?.daily_limit ?? 0);
    const remaining = Number(
      budget?.remaining_tokens ?? Math.max(0, limit - used),
    );
    const ratio =
      typeof budget?.utilization_ratio === "number" &&
      Number.isFinite(budget.utilization_ratio)
        ? budget.utilization_ratio
        : limit > 0
          ? used / limit
          : 0;
    budgetCard.addEventListener("click", () => {
      if (!isDisposed()) {
        emitPetWindowCue({ kind: "budget_check", ratio });
      }
    });
    if (lastObservedTab !== "models") {
      emitPetWindowCue({ kind: "budget_check", ratio });
    }
    const pctText = `${Math.round(ratio * 100)}%`;
    const budgetVariant =
      ratio >= 0.95 ? "danger" : ratio >= 0.8 ? "warn" : "success";

    const budgetHead = createEl("div", "panel-card-head");
    budgetHead.append(
      createEl("h3", "panel-card-title", "当日 Token 预算门禁"),
      createPill(
        !snap
          ? "等待桥接"
          : budget?.enabled === false
            ? "未启用"
            : `已用 ${pctText}`,
        !snap ? "info" : budgetVariant,
      ),
    );
    budgetCard.append(
      budgetHead,
      createMeter("日预算占用率", ratio * 100, 100, pctText, budgetVariant),
    );
    const budgetKv = createEl("div", "kv-list");
    budgetKv.append(
      createKvRow("当日已消耗", used.toLocaleString()),
      createKvRow("在途预留量", reserved.toLocaleString()),
      createKvRow("主人私聊保留额", ownerReserve.toLocaleString()),
      createKvRow("当日硬上限", limit > 0 ? limit.toLocaleString() : "未限制"),
      createKvRow("当前剩余额度", remaining.toLocaleString()),
    );
    budgetCard.append(budgetKv);

    // Provider Health Card
    const ph = snap?.provider_health;
    const phHealthy = ph ? ph.healthy !== false && !ph.any_circuit_open : false;
    const providerCard = createEl("section", "panel-card");
    const providerHead = createEl("div", "panel-card-head");
    providerHead.append(
      createEl("h3", "panel-card-title", "模型通道健康与熔断"),
      createPill(
        !snap
          ? "等待桥接"
          : ph?.any_circuit_open
            ? "熔断开启"
            : phHealthy
              ? "健康在线"
              : "异常降级",
        !snap ? "info" : ph?.any_circuit_open ? "danger" : phHealthy ? "success" : "warn",
      ),
    );
    const providerKv = createEl("div", "kv-list");
    providerKv.append(
      createKvRow(
        "当前活跃通道",
        String(ph?.active_provider || ph?.primary_provider || "默认主力"),
      ),
      createKvRow(
        "主通道 / 备用通道",
        `${String(ph?.primary_provider || "—")} / ${String(ph?.fallback_provider || "未配置")}`,
      ),
      createKvRow("累计模型异常", String(ph?.total_llm_errors ?? 0)),
      createKvRow(
        "最近异常分类",
        ph?.last_error_category ? String(ph.last_error_category) : "无",
      ),
      createKvRow(
        "快照更新时间",
        snap ? formatUnixTimestamp(snap.updated_at) : "—",
      ),
    );
    providerCard.append(providerHead, providerKv);

    topGrid.append(budgetCard, providerCard);
    main.append(topGrid);

    // Model Config Card (isolated model subset of whitelist)
    const modelSpecs = state.configSchema.filter((spec) =>
      MODEL_CONFIG_KEYS.has(spec.key),
    );
    const cfgCard = createEl("section", "panel-card");
    const cfgHead = createEl("div", "panel-card-head");
    cfgHead.append(
      createEl("h3", "panel-card-title", "模型网关与密钥配置"),
      createPill(`共 ${modelSpecs.length} 项模型字段`, "info"),
    );
    cfgCard.append(
      cfgHead,
      createBanner({
        tone: "info",
        text: "API Key 永不回显明文；留空或保持掩码绝不覆盖原密钥。修改通道或模型后需重启核心生效。",
      }),
    );

    if (state.configBanner) {
      const cfgBannerEl = createBanner(state.configBanner);
      if (state.configNeedsRestartHint && state.supervisorStatus) {
        const quickRestart = createEl(
          "button",
          "panel-btn panel-btn--primary",
          "立即重启生效",
        );
        quickRestart.type = "button";
        quickRestart.disabled = state.supervisorBusy;
        quickRestart.addEventListener("click", () => {
          if (!isDisposed()) {
            void controller.restartCore();
          }
        });
        cfgBannerEl.append(quickRestart);
      }
      cfgCard.append(cfgBannerEl);
    }

    if (modelSpecs.length === 0) {
      cfgCard.append(
        createEl(
          "div",
          "panel-empty",
          state.configLoading
            ? "正在从本机 Supervisor 读取模型白名单配置…"
            : "未能读取到模型配置项，请确认 Supervisor 守护进程已启动后点击刷新。",
        ),
      );
      main.append(cfgCard);
      return;
    }

    const form = createEl("form");
    form.addEventListener("submit", (ev) => {
      ev.preventDefault();
      if (!isDisposed()) {
        void controller.saveConfig();
      }
    });

    const grid = createEl("div", "config-form-grid");
    for (const spec of modelSpecs) {
      grid.append(renderConfigField(spec, state));
    }

    const formActions = createEl("div", "panel-actions-row");
    formActions.style.marginTop = "12px";
    formActions.style.justifyContent = "flex-end";

    const resetBtn = createEl("button", "panel-btn", "重置修改");
    resetBtn.type = "button";
    resetBtn.disabled = state.configSaving;
    resetBtn.addEventListener("click", () => {
      if (!isDisposed()) {
        controller.resetConfigDraft();
        lastMainRenderKey = "";
        renderMain(controller.getState());
      }
    });

    const saveBtn = createEl(
      "button",
      "panel-btn panel-btn--primary",
      state.configSaving ? "保存中…" : "保存模型配置",
    );
    saveBtn.type = "submit";
    saveBtn.disabled = state.configSaving;

    formActions.append(resetBtn, saveBtn);
    form.append(grid, formActions);
    cfgCard.append(form);
    main.append(cfgCard);
  }

  function renderAffectTile(
    def: {
      id: DesktopAffectItemView["flavor_id"];
      label: string;
      polarity: "positive" | "negative";
    },
    active: DesktopAffectItemView | null,
  ): HTMLDivElement {
    const isActive = active !== null;
    const rawIntensity =
      active && typeof active.intensity === "number" && Number.isFinite(active.intensity)
        ? Math.max(0, Math.min(1, active.intensity))
        : isActive
          ? 0.5
          : 0;
    const pct = Math.round(rawIntensity * 100);
    const polarityClass =
      def.polarity === "negative" ? "affect-tile--negative" : "affect-tile--positive";
    const tile = createEl(
      "div",
      `affect-tile ${polarityClass} ${isActive ? "affect-tile--active" : "affect-tile--idle"}`,
    );

    const top = createEl("div", "affect-tile-top");
    top.append(
      createEl("span", "affect-tile-name", active?.label_zh || def.label),
      createEl("span", "affect-tile-pct", `${pct}%`),
    );

    const track = createEl("div", "affect-tile-track");
    const fill = createEl("div", "affect-tile-fill");
    fill.style.width = `${pct}%`;
    track.append(fill);

    const metaText = active
      ? `${STAGE_LABELS[active.stage] ?? active.stage} · ${active.target_scope === "owner" ? "主人" : "外部"} · ${formatDurationSeconds(active.remaining_seconds)}`
      : "平静";
    const meta = createEl("div", "affect-tile-meta", metaText);

    tile.append(top, track, meta);
    return tile;
  }

  // ==================== Tab 2: Memory Approval ====================

  function renderMemoryTab(state: PanelState): void {
    const header = createEl("div", "panel-header");
    const titles = createEl("div");
    titles.append(
      createEl("h2", undefined, "活体记忆一键审批流"),
      createEl(
        "p",
        "panel-header-desc",
        "审查待晋升的记忆候选：一键通过写入深度记忆，或拒绝落入墓碑（永不复活），并同步刷新桌宠微光角标。",
      ),
    );
    const actions = createEl("div", "panel-actions-row");
    actions.append(createPill(`待审批 ${state.memories.length} 项`, "info"));
    const refreshBtn = createEl(
      "button",
      "panel-btn",
      state.memoriesLoading ? "刷新中…" : "刷新列表",
    );
    refreshBtn.type = "button";
    refreshBtn.disabled = state.memoriesLoading;
    refreshBtn.addEventListener("click", () => {
      if (!isDisposed()) {
        void controller.refreshMemories();
      }
    });
    actions.append(refreshBtn);
    header.append(titles, actions);
    main.append(header);

    if (state.memoryBanner) {
      main.append(createBanner(state.memoryBanner));
    }

    if (state.memoriesError) {
      main.append(
        createBanner({
          tone: "error",
          text: `读取待审批记忆失败：${state.memoriesError}`,
        }),
      );
    }

    if (state.memories.length === 0) {
      main.append(
        createEl(
          "div",
          "panel-empty",
          state.memoriesLoading
            ? "正在拉取待审批记忆候选…"
            : "当前没有待审批的活体记忆候选。",
        ),
      );
      return;
    }

    const list = createEl("div", "memory-list");
    for (const item of state.memories) {
      list.append(renderMemoryCard(item, state.memoryInFlightIds.includes(item.candidate_id)));
    }
    main.append(list);
  }

  function renderMemoryCard(
    item: DesktopMemoryCandidateView,
    busy: boolean,
  ): HTMLElement {
    const card = createEl("article", "memory-card");
    const top = createEl("div", "memory-card-top");
    const badges = createEl("div", "memory-badges");
    badges.append(
      createPill(`#${item.candidate_id}`),
      createPill(item.category || "未分类", "info"),
      createPill(SOURCE_KIND_LABELS[item.source_kind] ?? item.source_kind),
      createPill(`置信度 ${Math.round(item.confidence * 100)}%`),
    );

    if (item.conflict_status !== "none") {
      const targetNote =
        item.conflict_target_ids.length > 0
          ? `（关联 #${item.conflict_target_ids.join(", #")}）`
          : "";
      badges.append(
        createPill(
          `${CONFLICT_STATUS_LABELS[item.conflict_status] ?? item.conflict_status}${targetNote}`,
          "warn",
        ),
      );
    }

    top.append(badges, createPill(formatTtlUntil(item.expires_at)));

    const summary = createEl("p", "memory-summary", item.summary);

    const meta = createEl("div", "memory-meta");
    meta.append(
      createEl("span", undefined, `证据条数：${item.evidence_count}`),
      createEl("span", undefined, `创建时间：${formatUnixTimestamp(item.created_at)}`),
    );

    const actions = createEl("div", "memory-actions");
    const rejectBtn = createEl(
      "button",
      "panel-btn panel-btn--danger",
      busy ? "处理中…" : "拒绝并落墓碑",
    );
    rejectBtn.type = "button";
    rejectBtn.disabled = busy;
    rejectBtn.addEventListener("click", () => {
      if (!isDisposed()) {
        void controller.rejectMemory(item.candidate_id);
      }
    });

    const approveBtn = createEl(
      "button",
      "panel-btn panel-btn--success",
      busy ? "处理中…" : "通过并入库",
    );
    approveBtn.type = "button";
    approveBtn.disabled = busy;
    approveBtn.addEventListener("click", () => {
      if (!isDisposed()) {
        void controller.approveMemory(item.candidate_id).then((res) => {
          if (res?.ok && !isDisposed()) {
            emitPetWindowCue({ kind: "memory_approved" });
          }
        });
      }
    });

    actions.append(rejectBtn, approveBtn);
    card.append(top, summary, meta, actions);
    return card;
  }

  // ==================== Tab 3: Config & Process ====================

  function renderConfigTab(state: PanelState): void {
    const header = createEl("div", "panel-header");
    const titles = createEl("div");
    titles.append(
      createEl("h2", undefined, "白名单安全配置与核心进程控制"),
      createEl(
        "p",
        "panel-header-desc",
        "通过本机 Supervisor 守护进程启停核心，安全编辑 15 项白名单配置；敏感密钥留空或掩码绝不回写。",
      ),
    );
    const actions = createEl("div", "panel-actions-row");
    const refreshBtn = createEl(
      "button",
      "panel-btn",
      state.configLoading ? "刷新中…" : "刷新状态与配置",
    );
    refreshBtn.type = "button";
    refreshBtn.disabled = state.configLoading || state.supervisorBusy;
    refreshBtn.addEventListener("click", () => {
      if (!isDisposed()) {
        void controller.refreshConfigAndStatus();
      }
    });
    actions.append(refreshBtn);
    header.append(titles, actions);
    main.append(header);

    // Process Control Card
    const procCard = createEl("section", "panel-card");
    const procHead = createEl("div", "panel-card-head");
    procHead.append(createEl("h3", "panel-card-title", "核心进程控制（Supervisor）"));

    const st = state.supervisorStatus;
    const isFailed = st?.state === "FAILED";
    const isRunning = st?.state === "RUNNING" || st?.state === "STARTING";
    const stateVariant = isFailed
      ? "danger"
      : isRunning
        ? "success"
        : st?.state === "RESTART_BACKOFF"
          ? "warn"
          : "info";

    if (st) {
      procHead.append(createPill(`状态：${st.state}`, stateVariant));
    } else {
      procHead.append(createPill("状态：未连接", "warn"));
    }
    procCard.append(procHead);

    if (isFailed) {
      const failedBanner = createBanner({
        tone: "error",
        text: "核心进程连续异常退出已进入 FAILED 熔断保护态。请先排查「日志与自检」中的脱敏错误，确认后点击右侧按钮人工恢复启动。",
      });
      const recoverBtn = createEl(
        "button",
        "panel-btn panel-btn--danger",
        state.supervisorBusy ? "恢复中…" : "人工确认恢复启动",
      );
      recoverBtn.type = "button";
      recoverBtn.disabled = state.supervisorBusy;
      recoverBtn.addEventListener("click", () => {
        if (!isDisposed()) {
          void controller.recoverFailedCore();
        }
      });
      failedBanner.append(recoverBtn);
      procCard.append(failedBanner);
    }

    if (state.supervisorError && !isFailed) {
      procCard.append(
        createBanner({
          tone: state.supervisorError.kind === "offline_mock" ? "info" : "warn",
          text: `${state.supervisorError.title}：${state.supervisorError.detail}`,
        }),
      );
    }

    if (state.supervisorBanner) {
      procCard.append(createBanner(state.supervisorBanner));
    }

    const procBar = createEl("div", "process-bar");
    const procMeta = createEl("div", "process-meta");
    if (st) {
      procMeta.append(
        createPill(`守护 PID：${st.pid ?? "—"}`),
        createPill(`核心 PID：${st.child_pid ?? "未运行"}`),
        createPill(`崩溃计数：${st.crash_count}`),
      );
      if (st.pending_restart || state.configNeedsRestartHint) {
        procMeta.append(createPill("存在待重启生效配置", "warn"));
      }
    } else {
      procMeta.append(createEl("span", "panel-card-sub", "Supervisor 未就绪时无法执行进程操作。"));
    }

    const procBtns = createEl("div", "panel-actions-row");
    const startBtn = createEl("button", "panel-btn panel-btn--success", "启动核心");
    startBtn.type = "button";
    startBtn.disabled = !st || state.supervisorBusy || isRunning || isFailed;
    startBtn.addEventListener("click", () => {
      if (!isDisposed()) {
        void controller.startCore();
      }
    });

    const stopBtn = createEl("button", "panel-btn", "停止核心");
    stopBtn.type = "button";
    stopBtn.disabled = !st || state.supervisorBusy || st.state === "STOPPED";
    stopBtn.addEventListener("click", () => {
      if (!isDisposed()) {
        void controller.stopCore();
      }
    });

    const restartBtn = createEl("button", "panel-btn panel-btn--primary", "重启核心");
    restartBtn.type = "button";
    restartBtn.disabled = !st || state.supervisorBusy;
    restartBtn.addEventListener("click", () => {
      if (!isDisposed()) {
        void controller.restartCore();
      }
    });

    procBtns.append(startBtn, stopBtn, restartBtn);
    procBar.append(procMeta, procBtns);
    procCard.append(procBar);
    main.append(procCard);

    // Config Form Card (runtime/channel subset; model fields live in Models & Token Budget tab)
    const runtimeSpecs = state.configSchema.filter(
      (spec) => !MODEL_CONFIG_KEYS.has(spec.key),
    );
    const cfgCard = createEl("section", "panel-card");
    const cfgHead = createEl("div", "panel-card-head");
    cfgHead.append(
      createEl("h3", "panel-card-title", "运行与渠道白名单配置"),
      createPill(`本页 ${runtimeSpecs.length} 项 · 模型配置已独立归类`, "info"),
    );
    const cfgInfoBanner = createBanner({
      tone: "info",
      text: "保存前 Supervisor 会自动备份原配置文件并执行原子写入；模型与密钥项已归类至「模型与 Token 预算」页。",
    });
    const jumpModelsBtn = createEl("button", "panel-btn", "前往模型与预算页");
    jumpModelsBtn.type = "button";
    jumpModelsBtn.addEventListener("click", () => {
      if (!isDisposed()) {
        controller.setActiveTab("models");
      }
    });
    cfgInfoBanner.append(jumpModelsBtn);
    cfgCard.append(cfgHead, cfgInfoBanner);

    if (state.configBanner) {
      const cfgBannerEl = createBanner(state.configBanner);
      if (state.configNeedsRestartHint && st) {
        const quickRestart = createEl(
          "button",
          "panel-btn panel-btn--primary",
          "立即重启生效",
        );
        quickRestart.type = "button";
        quickRestart.disabled = state.supervisorBusy;
        quickRestart.addEventListener("click", () => {
          if (!isDisposed()) {
            void controller.restartCore();
          }
        });
        cfgBannerEl.append(quickRestart);
      }
      cfgCard.append(cfgBannerEl);
    }

    if (runtimeSpecs.length === 0) {
      cfgCard.append(
        createEl(
          "div",
          "panel-empty",
          state.configLoading
            ? "正在从本机 Supervisor 读取白名单配置…"
            : "未能读取到白名单配置列表。请确认 Supervisor 守护进程已启动后点击刷新。",
        ),
      );
      main.append(cfgCard);
      return;
    }

    const form = createEl("form");
    form.addEventListener("submit", (ev) => {
      ev.preventDefault();
      if (!isDisposed()) {
        void controller.saveConfig();
      }
    });

    const grid = createEl("div", "config-form-grid");
    for (const spec of runtimeSpecs) {
      grid.append(renderConfigField(spec, state));
    }

    const formActions = createEl("div", "panel-actions-row");
    formActions.style.marginTop = "12px";
    formActions.style.justifyContent = "flex-end";

    const resetBtn = createEl("button", "panel-btn", "重置未保存修改");
    resetBtn.type = "button";
    resetBtn.disabled = state.configSaving;
    resetBtn.addEventListener("click", () => {
      if (!isDisposed()) {
        controller.resetConfigDraft();
        lastMainRenderKey = "";
        renderMain(controller.getState());
      }
    });

    const saveBtn = createEl(
      "button",
      "panel-btn panel-btn--primary",
      state.configSaving ? "保存中…" : "保存白名单配置",
    );
    saveBtn.type = "submit";
    saveBtn.disabled = state.configSaving;

    formActions.append(resetBtn, saveBtn);
    form.append(grid, formActions);
    cfgCard.append(form);
    main.append(cfgCard);
  }

  function renderConfigField(
    spec: SupervisorConfigSpec,
    state: PanelState,
  ): HTMLDivElement {
    const entry = state.configValues[spec.key];
    const draftVal = state.configDraft[spec.key] ?? "";
    const fieldError = state.configFieldErrors[spec.key];

    const field = createEl("div", fieldError ? "config-field has-error" : "config-field");
    const head = createEl("div", "config-field-head");
    const labelWrap = createEl("div");
    labelWrap.append(
      createEl("div", "config-field-label", CONFIG_KEY_LABELS[spec.key] ?? spec.key),
      createEl("div", "config-field-key", spec.key),
    );
    head.append(labelWrap);

    const tags = createEl("div", "memory-badges");
    if (spec.restart_required) {
      tags.append(createPill("需要重启生效", "warn"));
    }
    if (spec.sensitive) {
      const hasVal = entry?.is_sensitive ? entry.has_value : false;
      tags.append(createPill(hasVal ? "已配置密钥" : "未配置", hasVal ? "success" : "info"));
    }
    head.append(tags);
    field.append(head);

    if (spec.value_type === "bool") {
      const select = createEl("select", "panel-select");
      for (const optVal of ["true", "false"]) {
        const opt = createEl("option", undefined, optVal === "true" ? "开启 (true)" : "关闭 (false)");
        opt.value = optVal;
        select.append(opt);
      }
      select.value = draftVal.toLowerCase() === "true" ? "true" : "false";
      select.addEventListener("change", () => {
        if (!isDisposed()) {
          controller.setConfigDraftValue(spec.key, select.value);
        }
      });
      field.append(select);
    } else if (spec.value_type === "enum") {
      const select = createEl("select", "panel-select");
      for (const allowedVal of spec.allowed) {
        const opt = createEl("option", undefined, allowedVal);
        opt.value = allowedVal;
        select.append(opt);
      }
      select.value = draftVal || spec.default;
      select.addEventListener("change", () => {
        if (!isDisposed()) {
          controller.setConfigDraftValue(spec.key, select.value);
        }
      });
      field.append(select);
    } else {
      const input = createEl("input", "panel-input");
      if (spec.sensitive) {
        input.type = "password";
        input.autocomplete = "off";
        input.placeholder =
          entry?.is_sensitive && entry.has_value
            ? "已配置（留空或保持掩码则不修改）"
            : "输入新值以设置密钥";
      } else if (spec.value_type === "int" || spec.value_type === "float") {
        input.type = "number";
        input.step = spec.value_type === "int" ? "1" : "any";
        if (spec.minimum !== null) {
          input.min = String(spec.minimum);
        }
        if (spec.maximum !== null) {
          input.max = String(spec.maximum);
        }
      } else {
        input.type = "text";
      }
      input.value = draftVal;
      input.addEventListener("input", () => {
        if (!isDisposed()) {
          controller.setConfigDraftValue(spec.key, input.value);
        }
      });
      field.append(input);
    }

    if (spec.minimum !== null || spec.maximum !== null) {
      const minText = spec.minimum !== null ? `最小 ${spec.minimum}` : "";
      const maxText = spec.maximum !== null ? `最大 ${spec.maximum}` : "";
      const rangeText = [minText, maxText].filter(Boolean).join(" · ");
      field.append(createEl("div", "config-field-hint", `范围：${rangeText}`));
    }

    if (fieldError) {
      field.append(createEl("div", "config-field-error", fieldError));
    }

    return field;
  }

  // ==================== Tab 4: Logs & Doctor ====================

  function renderLogsTab(state: PanelState): void {
    const header = createEl("div", "panel-header");
    const titles = createEl("div");
    titles.append(
      createEl("h2", undefined, "脱敏实时日志与 Doctor 只读自检"),
      createEl(
        "p",
        "panel-header-desc",
        "按运行流与错误流分流浏览脱敏日志，并执行只读 Doctor 环境健康诊断。",
      ),
    );
    header.append(titles);
    main.append(header);

    // Logs Card
    const logCard = createEl("section", "panel-card");
    const logHead = createEl("div", "panel-card-head");
    logHead.append(createEl("h3", "panel-card-title", "Supervisor 脱敏实时日志"));

    const logControls = createEl("div", "panel-actions-row");
    const autoPollLabel = createEl("label", "panel-pill");
    autoPollLabel.style.cursor = "pointer";
    const autoPollInput = createEl("input");
    autoPollInput.type = "checkbox";
    autoPollInput.checked = state.logAutoPoll;
    autoPollInput.addEventListener("change", () => {
      if (!isDisposed()) {
        controller.setLogAutoPoll(autoPollInput.checked);
      }
    });
    autoPollLabel.append(autoPollInput, createEl("span", undefined, "自动轮询"));

    const refreshLogsBtn = createEl(
      "button",
      "panel-btn",
      state.logsLoading ? "拉取中…" : "刷新日志",
    );
    refreshLogsBtn.type = "button";
    refreshLogsBtn.disabled = state.logsLoading;
    refreshLogsBtn.addEventListener("click", () => {
      if (!isDisposed()) {
        void controller.refreshLogs();
      }
    });
    logControls.append(autoPollLabel, refreshLogsBtn);
    logHead.append(logControls);
    logCard.append(logHead);

    const toolbar = createEl("div", "log-toolbar");
    const pills = createEl("div", "filter-pills");
    const filters: readonly { id: SupervisorLogStreamFilter; label: string }[] = [
      { id: "all", label: "全部" },
      { id: "bot", label: "Bot 运行" },
      { id: "error", label: "错误" },
    ];
    for (const f of filters) {
      const pill = createEl(
        "button",
        f.id === state.logStreamFilter ? "filter-pill is-active" : "filter-pill",
        f.label,
      );
      pill.type = "button";
      pill.addEventListener("click", () => {
        if (!isDisposed()) {
          controller.setLogStreamFilter(f.id);
        }
      });
      pills.append(pill);
    }

    const logOutputHost = createEl("div");
    const renderLogOutput = (currentState: PanelState): void => {
      logOutputHost.replaceChildren();
      const filteredLogs = controller.getFilteredLogs();
      if (filteredLogs.length === 0) {
        logOutputHost.append(
          createEl(
            "div",
            "panel-empty",
            currentState.logs.length === 0
              ? "暂无可显示的脱敏日志。"
              : "当前筛选条件下暂无匹配日志。",
          ),
        );
      } else {
        const consoleEl = createEl("div", "log-console");
        for (const entry of filteredLogs) {
          const line = createEl("div", "log-line");
          line.append(
            createEl("span", `log-level log-level--${entry.level}`, `[${entry.level}]`),
            createEl("span", undefined, entry.message),
          );
          consoleEl.append(line);
        }
        logOutputHost.append(consoleEl);
      }
    };

    const searchInput = createEl("input", "panel-input");
    searchInput.type = "search";
    searchInput.style.maxWidth = "240px";
    searchInput.placeholder = "按关键字筛选日志…";
    searchInput.value = state.logKeyword;
    searchInput.addEventListener("input", () => {
      if (!isDisposed()) {
        controller.setLogKeyword(searchInput.value);
        renderLogOutput(controller.getState());
      }
    });
    toolbar.append(pills, searchInput);
    logCard.append(toolbar);

    if (state.logsError) {
      logCard.append(
        createBanner({
          tone: state.logsError.kind === "offline_mock" ? "info" : "warn",
          text: `${state.logsError.title}：${state.logsError.detail}`,
        }),
      );
    }

    renderLogOutput(state);
    logCard.append(logOutputHost);
    main.append(logCard);

    // Doctor Summary Card
    const docCard = createEl("section", "panel-card");
    const docHead = createEl("div", "panel-card-head");
    docHead.append(createEl("h3", "panel-card-title", "Doctor 只读环境自检"));
    const recheckBtn = createEl(
      "button",
      "panel-btn panel-btn--primary",
      state.doctorLoading ? "自检中…" : "重新执行只读自检",
    );
    recheckBtn.type = "button";
    recheckBtn.disabled = state.doctorLoading;
    recheckBtn.addEventListener("click", () => {
      if (!isDisposed()) {
        void controller.refreshDoctor();
      }
    });
    docHead.append(recheckBtn);
    docCard.append(docHead);

    if (state.doctorError) {
      docCard.append(
        createBanner({
          tone: "error",
          text: `获取 Doctor 自检摘要失败：${state.doctorError}`,
        }),
      );
    }

    const doc = state.doctorSummary;
    if (!doc) {
      docCard.append(
        createEl(
          "div",
          "panel-empty",
          state.doctorLoading
            ? "正在获取只读自检摘要…"
            : "尚未获取自检摘要，点击上方按钮可执行只读自检。",
        ),
      );
    } else {
      const summaryBar = createEl("div", "doctor-summary-bar");
      summaryBar.append(
        createPill(`模式：${doc.mode}`, "info"),
        createPill(`PASS ${doc.summary.pass}`, "success"),
        createPill(`WARN ${doc.summary.warn}`, doc.summary.warn > 0 ? "warn" : undefined),
        createPill(`FAIL ${doc.summary.fail}`, doc.summary.fail > 0 ? "danger" : undefined),
        createPill(`SKIPPED ${doc.summary.skipped}`),
        createPill(`自检时间 ${formatUnixTimestamp(doc.checked_at)}`),
      );
      docCard.append(summaryBar);

      const checkList = createEl("div", "doctor-check-list");
      for (const chk of doc.checks) {
        checkList.append(renderDoctorCheckCard(chk));
      }
      docCard.append(checkList);
    }

    main.append(docCard);
  }

  function renderDoctorCheckCard(check: DesktopDoctorCheckView): HTMLDivElement {
    const card = createEl("div", "doctor-check-card");
    const head = createEl("div", "panel-card-head");
    const variant =
      check.status === "PASS"
        ? "success"
        : check.status === "WARN"
          ? "warn"
          : check.status === "FAIL"
            ? "danger"
            : "info";
    head.append(
      createEl("span", "config-field-label", check.name),
      createPill(check.status, variant),
    );
    card.append(head);
    if (check.error_category) {
      card.append(createEl("div", "config-field-hint", `分类：${check.error_category}`));
    }
    if (check.advice) {
      card.append(createEl("div", "panel-card-sub", check.advice));
    }
    return card;
  }

  // ==================== Tab 5: Desktop Local Settings ====================

  function renderSettingsTab(state: PanelState): void {
    const header = createEl("div", "panel-header");
    const titles = createEl("div");
    titles.append(
      createEl("h2", undefined, "桌面端本地设置"),
      createEl(
        "p",
        "panel-header-desc",
        "管理桌宠素材包、全局隐身热键、全屏暂停、贴边方向、音量缩放与主题显示。",
      ),
    );
    header.append(titles);
    main.append(header);

    main.append(
      createBanner({
        tone: "info",
        text: "此处所有修改仅保存在桌面端本地 prefs.json，仅影响桌面陪伴外观与交互，绝不会改写任何后端配置。",
      }),
    );

    if (state.settingsBanner) {
      main.append(createBanner(state.settingsBanner));
    }

    const card = createEl("section", "panel-card");

    // 1. Asset pack selector
    const packRow = createSettingsRow(
      "本地素材包",
      "切换桌宠使用的离线素材包（支持默认猫娘包与内置静态降级包）。",
    );
    const packSelect = createEl("select", "panel-select");
    packSelect.style.minWidth = "180px";
    for (const packId of state.availablePacks) {
      const label =
        packId === "fallback_static"
          ? "fallback_static（内置极简静态包）"
          : packId === "catgirl_default"
            ? "catgirl_default（默认猫娘陪伴包）"
            : packId;
      const opt = createEl("option", undefined, label);
      opt.value = packId;
      packSelect.append(opt);
    }
    packSelect.value = state.prefs.pack_id;
    packSelect.disabled = state.settingsSaving;
    packSelect.addEventListener("change", () => {
      if (!isDisposed()) {
        void controller.saveLocalPrefs({ pack_id: packSelect.value });
      }
    });
    packRow.control.append(packSelect);
    card.append(packRow.row);

    // 2. Stealth hotkey
    const hotkeyRow = createSettingsRow(
      "一键隐身全局热键",
      "随时快速隐藏/恢复桌宠；若新热键与系统冲突将自动回滚保留原热键。",
    );
    const hotkeyInput = createEl("input", "panel-input");
    hotkeyInput.type = "text";
    hotkeyInput.style.width = "160px";
    hotkeyInput.value = state.prefs.stealth_hotkey;
    hotkeyInput.disabled = state.settingsSaving;
    const hotkeySaveBtn = createEl("button", "panel-btn panel-btn--primary", "应用热键");
    hotkeySaveBtn.type = "button";
    hotkeySaveBtn.disabled = state.settingsSaving;
    hotkeySaveBtn.addEventListener("click", () => {
      if (!isDisposed()) {
        const nextKey = hotkeyInput.value.trim();
        if (nextKey) {
          void controller.saveLocalPrefs({ stealth_hotkey: nextKey });
        }
      }
    });
    hotkeyRow.control.append(hotkeyInput, hotkeySaveBtn);
    card.append(hotkeyRow.row);

    // 3. Fullscreen auto-pause
    card.append(
      createBooleanSettingRow(
        "全屏应用自动暂停渲染",
        "检测到全屏游戏、会议或视频播放时自动暂停动画与音效以节省资源。",
        state.prefs.auto_pause_fullscreen,
        state.settingsSaving,
        (checked) => void controller.saveLocalPrefs({ auto_pause_fullscreen: checked }),
      ),
    );

    // 4. DND
    card.append(
      createBooleanSettingRow(
        "勿扰模式 (DND)",
        "开启后静默桌宠气泡与提示音效，专注不被打扰。",
        state.prefs.dnd_enabled,
        state.settingsSaving,
        (checked) => void controller.saveLocalPrefs({ dnd_enabled: checked }),
      ),
    );

    // 5. Edge Dock side + toggle
    const dockRow = createSettingsRow(
      "屏幕侧边贴边方向",
      state.prefs.docked ? "当前处于贴边探头状态。" : "当前处于桌面自由悬浮状态。",
    );
    const dockSelect = createEl("select", "panel-select");
    dockSelect.style.width = "110px";
    for (const side of [
      { v: "left", l: "贴靠左侧" },
      { v: "right", l: "贴靠右侧" },
    ] as const) {
      const opt = createEl("option", undefined, side.l);
      opt.value = side.v;
      dockSelect.append(opt);
    }
    dockSelect.value = state.prefs.dock_side;
    dockSelect.disabled = state.settingsSaving;
    dockSelect.addEventListener("change", () => {
      if (!isDisposed()) {
        const side = dockSelect.value as EdgeDockSide;
        void controller.saveLocalPrefs({ dock_side: side });
      }
    });
    const dockToggleBtn = createEl(
      "button",
      "panel-btn",
      state.prefs.docked ? "取消贴边" : "立即贴边探头",
    );
    dockToggleBtn.type = "button";
    dockToggleBtn.disabled = state.settingsSaving;
    dockToggleBtn.addEventListener("click", () => {
      if (!isDisposed()) {
        void controller.toggleEdgeDock(dockSelect.value as EdgeDockSide);
      }
    });
    dockRow.control.append(dockSelect, dockToggleBtn);
    card.append(dockRow.row);

    // 6. Mute
    card.append(
      createBooleanSettingRow(
        "互动音效静音",
        "静音抚摸、投喂、情绪反馈等本地互动提示音。",
        state.prefs.muted,
        state.settingsSaving,
        (checked) => void controller.saveLocalPrefs({ muted: checked }),
      ),
    );

    // 7. Scale slider (0.5..=2.0)
    const scaleRow = createSettingsRow(
      "桌宠缩放比例",
      "调节桌宠渲染大小（范围 0.50x ~ 2.00x）。",
    );
    const scaleWrap = createEl("div", "settings-range-wrap");
    const scaleRange = createEl("input");
    scaleRange.type = "range";
    scaleRange.min = "0.5";
    scaleRange.max = "2.0";
    scaleRange.step = "0.05";
    scaleRange.value = String(state.prefs.scale);
    scaleRange.disabled = state.settingsSaving;
    const scaleLabel = createEl("span", "panel-pill", `${state.prefs.scale.toFixed(2)}x`);
    scaleRange.addEventListener("input", () => {
      scaleLabel.textContent = `${Number(scaleRange.value).toFixed(2)}x`;
    });
    scaleRange.addEventListener("change", () => {
      if (!isDisposed()) {
        const nextScale = Number(scaleRange.value);
        if (Number.isFinite(nextScale)) {
          void controller.saveLocalPrefs({ scale: nextScale });
        }
      }
    });
    scaleWrap.append(scaleRange, scaleLabel);
    scaleRow.control.append(scaleWrap);
    card.append(scaleRow.row);

    // 8. Theme Mode
    const themeRow = createSettingsRow(
      "星光主题模式",
      "跟随系统或强制切换暖色浅色 / 柔光深色双主题。",
    );
    const themeSelect = createEl("select", "panel-select");
    themeSelect.style.width = "140px";
    for (const mode of [
      { v: "system", l: "跟随系统" },
      { v: "light", l: "暖色浅色" },
      { v: "dark", l: "柔光深色" },
    ] as const) {
      const opt = createEl("option", undefined, mode.l);
      opt.value = mode.v;
      themeSelect.append(opt);
    }
    themeSelect.value = state.prefs.theme_mode;
    themeSelect.disabled = state.settingsSaving;
    themeSelect.addEventListener("change", () => {
      if (!isDisposed()) {
        void controller.saveLocalPrefs({ theme_mode: themeSelect.value as ThemeMode });
      }
    });
    themeRow.control.append(themeSelect);
    card.append(themeRow.row);

    // 9. Night Dim
    card.append(
      createBooleanSettingRow(
        "夜间柔光护眼模式",
        "晚间 22:00 - 次日 06:00 自动微降亮度，陪伴不刺眼。",
        state.prefs.night_dim_enabled,
        state.settingsSaving,
        (checked) => void controller.saveLocalPrefs({ night_dim_enabled: checked }),
      ),
    );

    main.append(card);
  }

  function createSettingsRow(
    title: string,
    desc: string,
  ): { row: HTMLDivElement; control: HTMLDivElement } {
    const row = createEl("div", "settings-row");
    const info = createEl("div", "settings-row-info");
    info.append(
      createEl("span", "settings-row-title", title),
      createEl("span", "settings-row-desc", desc),
    );
    const control = createEl("div", "settings-control");
    row.append(info, control);
    return { row, control };
  }

  function createBooleanSettingRow(
    title: string,
    desc: string,
    checked: boolean,
    disabled: boolean,
    onChange: (next: boolean) => void,
  ): HTMLDivElement {
    const { row, control } = createSettingsRow(title, desc);
    const toggle = createEl("input");
    toggle.type = "checkbox";
    toggle.checked = checked;
    toggle.disabled = disabled;
    toggle.addEventListener("change", () => {
      if (!isDisposed()) {
        onChange(toggle.checked);
      }
    });
    control.append(toggle, createEl("span", "kv-label", checked ? "已开启" : "已关闭"));
    return row;
  }

  function renderMain(state: PanelState): void {
    if (isDisposed()) {
      return;
    }
    const nextKey = computeTabRenderKey(state);
    if (nextKey === lastMainRenderKey) {
      return;
    }
    lastMainRenderKey = nextKey;
    pomoCardHost = null;
    main.replaceChildren();

    switch (state.activeTab) {
      case "interact":
        renderInteractTab(state);
        break;
      case "overview":
        renderOverviewTab(state);
        break;
      case "models":
        renderModelsTab(state);
        break;
      case "memory":
        renderMemoryTab(state);
        break;
      case "config":
        renderConfigTab(state);
        renderLogsTab(state);
        break;
      case "logs":
        renderLogsTab(state);
        break;
      case "settings":
        renderSettingsTab(state);
        break;
    }
    lastObservedTab = state.activeTab;
  }

  function render(state: PanelState): void {
    if (isDisposed()) {
      return;
    }
    syncTheme(state);
    renderSidebar(state);
    renderMain(state);
  }

  const onPanelTabEvent = (ev: Event): void => {
    if (isDisposed()) {
      return;
    }
    const custom = ev as CustomEvent<{ tab?: string }>;
    const nextTab = normalizePanelTab(custom.detail?.tab);
    controller.setActiveTab(nextTab);
  };

  const onPanelKeyDown = (ev: KeyboardEvent): void => {
    if (isDisposed()) {
      return;
    }
    if (ev.key === "Escape") {
      ev.preventDefault();
      void hidePanelReliable();
    }
  };

  function cleanup(): void {
    if (disposed) {
      return;
    }
    disposed = true;
    signal?.removeEventListener("abort", cleanup);
    if (typeof window !== "undefined") {
      window.removeEventListener("muai:panel-tab", onPanelTabEvent);
      window.removeEventListener("keydown", onPanelKeyDown);
    }
    if (nightTimer !== null) {
      clearInterval(nightTimer);
      nightTimer = null;
    }
    if (pomoRefreshTimer !== null) {
      clearInterval(pomoRefreshTimer);
      pomoRefreshTimer = null;
    }
    unsubPomo?.();
    unsubPomo = null;
    unsubController?.();
    unsubController = null;
    controller.dispose();
  }

  if (isDisposed()) {
    cleanup();
    return {
      dispose: cleanup,
      setActiveTab: () => {},
      getController: () => controller,
    };
  }

  signal?.addEventListener("abort", cleanup, { once: true });

  if (typeof window !== "undefined") {
    window.addEventListener("muai:panel-tab", onPanelTabEvent);
    window.addEventListener("keydown", onPanelKeyDown);
  }

  unsubController = controller.subscribe((state) => {
    render(state);
  });

  unsubPomo = subscribePomodoroState((next) => {
    if (isDisposed()) {
      return;
    }
    pomoState = next;
    if (pomoCardHost) {
      renderPomodoroCardBody(pomoCardHost);
    }
  });

  pomoRefreshTimer = setInterval(() => {
    if (isDisposed() || pomoState.status !== "running") {
      return;
    }
    const { state: ticked, justCompleted } = tickPomodoroState(pomoState, Date.now());
    pomoState = ticked;
    if (justCompleted) {
      savePomodoroState(ticked);
    }
    if (pomoCardHost) {
      renderPomodoroCardBody(pomoCardHost);
    }
  }, 1000);

  nightTimer = setInterval(() => {
    if (!isDisposed()) {
      syncTheme(controller.getState());
    }
  }, 60_000);

  await controller.start();
  if (isDisposed()) {
    cleanup();
    return {
      dispose: cleanup,
      setActiveTab: () => {},
      getController: () => controller,
    };
  }

  return {
    dispose: cleanup,
    setActiveTab: (tab: PanelTab) => {
      if (!isDisposed()) {
        controller.setActiveTab(tab);
      }
    },
    getController: () => controller,
  };
}
