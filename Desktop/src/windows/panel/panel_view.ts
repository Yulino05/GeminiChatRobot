import "./panel.css";
import {
  DesktopIpcClient,
  loadPomodoroState,
  savePomodoroState,
  subscribePomodoroState,
  tickPomodoroState,
  type PomodoroState,
  type UnlistenFn,
} from "../../bridge";
import type { PanelTab } from "../../types";
import { applyDocumentTheme, isNightHour } from "../pet/pet_controller";
import {
  PanelController,
  normalizePanelTab,
  resolvePanelTab,
  type PanelState,
} from "./panel_controller";
import { computeTabRenderKey } from "./panel_types";
import {
  createEl,
  hidePanelWindowReliable,
  runHostWindowAction,
  type PanelTabRenderContext,
} from "./ui_kit";
import { createInteractTabRenderer } from "./tabs/interact_tab";
import { renderMoodTab } from "./tabs/mood_tab";
import { renderMemoryTab } from "./tabs/memory_tab";
import { renderModelsTab } from "./tabs/models_tab";
import {
  renderRuntimeConfigSection,
  renderRuntimeLogsSection,
} from "./tabs/runtime_tab";
import { renderSettingsTab } from "./tabs/settings_tab";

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

  const isDisposed = (): boolean =>
    disposed || Boolean(signal?.aborted) || controller.isDisposed();

  // Root Shell (Frameless Hakimi-Style Crystal Glass Card)
  const hidePanelReliable = (): Promise<void> => hidePanelWindowReliable(ipc);

  const frame = createEl("div", "panel-frame");
  const shell = createEl("div", "panel-shell");

  frame.addEventListener("pointerdown", (ev) => {
    if (!isDisposed() && ev.target === frame) {
      void hidePanelReliable();
    }
  });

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

  const tabCtx: PanelTabRenderContext = {
    main,
    controller,
    ipc,
    isDisposed,
    forceRerenderMain: () => {
      lastMainRenderKey = "";
      renderMain(controller.getState());
    },
    getLastObservedTab: () => lastObservedTab,
  };

  const interactTab = createInteractTabRenderer(
    tabCtx,
    () => pomoState,
    (next) => {
      pomoState = next;
    },
  );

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
      const pendingCount =
        state.sync.snapshot?.pending_approval_count ?? state.memories.length;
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

  function renderMain(state: PanelState): void {
    if (isDisposed()) {
      return;
    }
    const nextKey = computeTabRenderKey(state);
    if (nextKey === lastMainRenderKey) {
      return;
    }
    lastMainRenderKey = nextKey;
    interactTab.clearPomodoroHost();
    main.replaceChildren();

    switch (state.activeTab) {
      case "interact":
        interactTab.render(state);
        break;
      case "overview":
        renderMoodTab(state, tabCtx);
        break;
      case "models":
        renderModelsTab(state, tabCtx);
        break;
      case "memory":
        renderMemoryTab(state, tabCtx);
        break;
      case "config":
        renderRuntimeConfigSection(state, tabCtx);
        renderRuntimeLogsSection(state, tabCtx);
        break;
      case "logs":
        renderRuntimeLogsSection(state, tabCtx);
        break;
      case "settings":
        renderSettingsTab(state, tabCtx);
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
    interactTab.refreshPomodoroCard();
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
    interactTab.refreshPomodoroCard();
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
