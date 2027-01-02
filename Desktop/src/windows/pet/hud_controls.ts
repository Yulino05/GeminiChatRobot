import type { DesktopPrefs, DesktopStateSnapshot } from "../../types";

const SVG_NS = "http://www.w3.org/2000/svg";

type ControlIconKind = "panel" | "dock" | "mute";

const CONTROL_ICON_FALLBACK: Record<ControlIconKind, string> = {
  panel: "☰",
  dock: "◧",
  mute: "♪",
};

const CONTROL_ICON_PATHS: Record<ControlIconKind, readonly string[]> = {
  panel: [
    "M5 7H19",
    "M5 12H19",
    "M5 17H19",
    "M9 5.2V8.8",
    "M15 10.2V13.8",
    "M10.5 15.2V18.8",
  ],
  dock: [
    "M4.5 6C4.5 5.2 5.2 4.5 6 4.5H18C18.8 4.5 19.5 5.2 19.5 6V18C19.5 18.8 18.8 19.5 18 19.5H6C5.2 19.5 4.5 18.8 4.5 18V6Z",
    "M14.5 4.5V19.5",
    "M11 9.5L8.5 12L11 14.5",
  ],
  mute: [
    "M5.5 9.5H9L13.8 5.8V18.2L9 14.5H5.5V9.5Z",
    "M16.8 9.2C17.8 10.3 18.3 11.1 18.3 12C18.3 12.9 17.8 13.7 16.8 14.8",
    "M18.8 7.2C20.3 8.6 21 10.2 21 12C21 13.8 20.3 15.4 18.8 16.8",
  ],
};

function createControlIcon(kind: ControlIconKind): Element {
  if (typeof document !== "undefined" && typeof document.createElementNS === "function") {
    const svg = document.createElementNS(SVG_NS, "svg");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("width", "15");
    svg.setAttribute("height", "15");
    svg.setAttribute("fill", "none");
    svg.setAttribute("stroke", "currentColor");
    svg.setAttribute("stroke-width", "1.8");
    svg.setAttribute("stroke-linecap", "round");
    svg.setAttribute("stroke-linejoin", "round");
    svg.setAttribute("class", "pet-ctrl-svg");
    svg.setAttribute("aria-hidden", "true");
    for (const d of CONTROL_ICON_PATHS[kind]) {
      const path = document.createElementNS(SVG_NS, "path");
      path.setAttribute("d", d);
      svg.appendChild(path);
    }
    return svg;
  }
  const icon = document.createElement("span");
  icon.className = "pet-ctrl-icon";
  icon.setAttribute("aria-hidden", "true");
  icon.textContent = CONTROL_ICON_FALLBACK[kind];
  return icon;
}

export interface PetHudControlsOptions {
  root: HTMLElement;
  stageWidth: number;
  stageHeight: number;
  isDisposed(): boolean;
  onGlintClick(): void;
  onPanelClick(): void;
  onDockClick(): void;
  onMuteClick(): void;
}

export interface PetHudControls {
  readonly glintBadge: HTMLButtonElement;
  readonly ctrlTipEl: HTMLDivElement;
  readonly controlsBar: HTMLDivElement;
  syncControlButtonStates(
    prefs: DesktopPrefs,
    snapshot: DesktopStateSnapshot | null,
  ): void;
  updateGlintBadge(snapshot: DesktopStateSnapshot | null): void;
  hideControlTip(): void;
  isInControlsHoverBridge(x: number, y: number, prefs: DesktopPrefs): boolean;
  containsTarget(target: Node): boolean;
  dispose(): void;
}

export function createPetHudControls(
  opts: PetHudControlsOptions,
): PetHudControls {
  let tipTimer: ReturnType<typeof setTimeout> | null = null;

  const glintBadge = document.createElement("button");
  glintBadge.type = "button";
  glintBadge.className = "pet-glint-badge";
  const glintDot = document.createElement("span");
  glintDot.className = "pet-glint-dot";
  const glintLabel = document.createElement("span");
  glintLabel.className = "pet-glint-label";
  glintBadge.append(glintDot, glintLabel);

  const ctrlTipEl = document.createElement("div");
  ctrlTipEl.className = "pet-ctrl-tip";
  ctrlTipEl.setAttribute("role", "tooltip");

  const controlsBar = document.createElement("div");
  controlsBar.className = "pet-controls";

  const panelBtn = document.createElement("button");
  panelBtn.type = "button";
  panelBtn.className = "pet-ctrl-btn";
  panelBtn.dataset.action = "panel";
  panelBtn.dataset.tip = "控制中心";
  panelBtn.setAttribute("aria-label", "打开控制中心");
  panelBtn.append(createControlIcon("panel"));
  const panelBadgeDot = document.createElement("span");
  panelBadgeDot.className = "pet-ctrl-dot";
  panelBtn.append(panelBadgeDot);

  const dockBtn = document.createElement("button");
  dockBtn.type = "button";
  dockBtn.className = "pet-ctrl-btn";
  dockBtn.dataset.action = "dock";
  dockBtn.dataset.tip = "贴边探头";
  dockBtn.setAttribute("aria-label", "切换侧边贴边探头");
  dockBtn.append(createControlIcon("dock"));

  const muteBtn = document.createElement("button");
  muteBtn.type = "button";
  muteBtn.className = "pet-ctrl-btn";
  muteBtn.dataset.action = "mute";
  muteBtn.dataset.tip = "静音";
  muteBtn.setAttribute("aria-label", "切换互动音效静音");
  muteBtn.append(createControlIcon("mute"));

  controlsBar.append(panelBtn, dockBtn, muteBtn);

  function hideControlTip(): void {
    if (tipTimer !== null) {
      globalThis.clearTimeout(tipTimer);
      tipTimer = null;
    }
    ctrlTipEl.classList.remove("is-visible");
  }

  function showControlTip(btn: HTMLButtonElement): void {
    if (opts.isDisposed()) {
      return;
    }
    const text = btn.dataset.tip?.trim();
    if (!text) {
      hideControlTip();
      return;
    }
    if (tipTimer !== null) {
      globalThis.clearTimeout(tipTimer);
    }
    tipTimer = globalThis.setTimeout(() => {
      if (opts.isDisposed()) {
        return;
      }
      ctrlTipEl.textContent = text;
      const rootRect = opts.root.getBoundingClientRect();
      const btnRect = btn.getBoundingClientRect();
      const centerX = Math.max(
        56,
        Math.min(
          opts.stageWidth - 56,
          btnRect.left - rootRect.left + btnRect.width / 2,
        ),
      );
      ctrlTipEl.style.left = `${Math.round(centerX)}px`;
      ctrlTipEl.classList.add("is-visible");
      tipTimer = null;
    }, 20);
  }

  const controlButtons = [panelBtn, dockBtn, muteBtn];
  const tipEnterHandlers = new Map<HTMLButtonElement, () => void>();
  for (const btn of controlButtons) {
    const handler = () => showControlTip(btn);
    tipEnterHandlers.set(btn, handler);
    btn.addEventListener("pointerenter", handler);
    btn.addEventListener("pointerleave", hideControlTip);
    btn.addEventListener("focus", handler);
    btn.addEventListener("blur", hideControlTip);
  }

  glintBadge.addEventListener("click", opts.onGlintClick);
  panelBtn.addEventListener("click", opts.onPanelClick);
  dockBtn.addEventListener("click", opts.onDockClick);
  muteBtn.addEventListener("click", opts.onMuteClick);

  function syncControlButtonStates(
    prefs: DesktopPrefs,
    snapshot: DesktopStateSnapshot | null,
  ): void {
    dockBtn.classList.toggle("is-active", prefs.docked);
    dockBtn.dataset.tip = prefs.docked ? "取消贴边探头" : "贴边探头";
    muteBtn.classList.toggle("is-active", prefs.muted);
    muteBtn.dataset.tip = prefs.muted ? "已静音（点击恢复）" : "静音";
    const pending = snapshot?.pending_approval_count ?? 0;
    panelBadgeDot.classList.toggle("is-visible", pending > 0);
    panelBtn.dataset.tip =
      pending > 0 ? `控制中心（待审 ${pending} 项）` : "控制中心";
  }

  function updateGlintBadge(snapshot: DesktopStateSnapshot | null): void {
    if (opts.isDisposed()) {
      return;
    }
    if (!snapshot) {
      glintBadge.classList.remove("is-visible");
      return;
    }
    const isSleeping =
      snapshot.activity_mode === "休眠" || snapshot.micro_state.is_sleeping;
    if (isSleeping) {
      glintBadge.classList.remove("is-visible");
      return;
    }

    const pending = snapshot.pending_approval_count;
    const glint = snapshot.background_glint;
    if (pending > 0) {
      glintLabel.textContent = `待审 ${pending}`;
      glintBadge.title = "点击打开记忆审批中心";
      glintBadge.classList.add("is-visible");
      return;
    }
    if (glint !== "none") {
      const labels: Record<string, string> = {
        thinking: "思考中",
        tool: "查资料",
        note: "记笔记",
        coding: "敲代码中",
        result: "已完成",
        approval: "有新事项",
      };
      glintLabel.textContent = labels[glint] ?? "忙碌中";
      glintBadge.title = "点击打开控制中心";
      glintBadge.classList.add("is-visible");
      return;
    }
    glintBadge.classList.remove("is-visible");
  }

  function isInControlsHoverBridge(
    x: number,
    y: number,
    prefs: DesktopPrefs,
  ): boolean {
    if (y < 244 || y > opts.stageHeight - 2) {
      return false;
    }
    if (prefs.docked) {
      return prefs.dock_side === "left"
        ? x >= 4 && x <= 156
        : x >= opts.stageWidth - 156 && x <= opts.stageWidth - 4;
    }
    return x >= 142 && x <= opts.stageWidth - 142;
  }

  return {
    glintBadge,
    ctrlTipEl,
    controlsBar,
    syncControlButtonStates,
    updateGlintBadge,
    hideControlTip,
    isInControlsHoverBridge,
    containsTarget: (target: Node) =>
      glintBadge.contains(target) || controlsBar.contains(target),
    dispose() {
      hideControlTip();
      for (const [btn, handler] of tipEnterHandlers) {
        btn.removeEventListener("pointerenter", handler);
        btn.removeEventListener("pointerleave", hideControlTip);
        btn.removeEventListener("focus", handler);
        btn.removeEventListener("blur", hideControlTip);
      }
      glintBadge.removeEventListener("click", opts.onGlintClick);
      panelBtn.removeEventListener("click", opts.onPanelClick);
      dockBtn.removeEventListener("click", opts.onDockClick);
      muteBtn.removeEventListener("click", opts.onMuteClick);
    },
  };
}
