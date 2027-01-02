import {
  isTauriRuntimeAvailable,
  type DesktopIpcClient,
} from "../../bridge";

export async function runHostWindowAction(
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

export async function hidePanelWindowReliable(
  ipc: DesktopIpcClient,
): Promise<void> {
  try {
    await ipc.windowClosePopover();
    return;
  } catch {
    // Fallback for non-Tauri / older hosts.
  }
  await runHostWindowAction("hide");
}
import type { SupervisorConfigSpec } from "../../bridge/supervisor_client";
import type { PanelTab } from "../../types";
import type {
  PanelBanner,
  PanelController,
  PanelState,
} from "./panel_controller";

export interface PanelTabRenderContext {
  readonly main: HTMLElement;
  readonly controller: PanelController;
  readonly ipc: DesktopIpcClient;
  isDisposed(): boolean;
  forceRerenderMain(): void;
  getLastObservedTab(): PanelTab | null;
}

export const MODEL_CONFIG_KEYS = new Set<string>([
  "LLM_PROVIDER",
  "GEMINI_API_KEY",
  "GEMINI_MODEL",
]);

export const CONFIG_KEY_LABELS: Readonly<Record<string, string>> = {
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

export function formatDurationSeconds(rawSec: number | null | undefined): string {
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

export function formatTtlUntil(expiresAtSec: number | null): string {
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

export function formatUnixTimestamp(tsSec: number | null | undefined): string {
  if (typeof tsSec !== "number" || !Number.isFinite(tsSec) || tsSec <= 0) {
    return "—";
  }
  const d = new Date(tsSec * 1000);
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

export function createEl<K extends keyof HTMLElementTagNameMap>(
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

export function createPill(
  text: string,
  variant?: "success" | "warn" | "danger" | "info",
): HTMLSpanElement {
  const cls = variant ? `panel-pill panel-pill--${variant}` : "panel-pill";
  return createEl("span", cls, text);
}

export function createBanner(banner: PanelBanner): HTMLDivElement {
  const el = createEl("div", `panel-banner panel-banner--${banner.tone}`);
  el.setAttribute("role", "status");
  el.append(createEl("span", undefined, banner.text));
  return el;
}

export function createKvRow(label: string, value: string): HTMLDivElement {
  const row = createEl("div", "kv-row");
  row.append(
    createEl("span", "kv-label", label),
    createEl("span", "kv-value", value),
  );
  return row;
}

export function createMeter(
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
    fillVariant
      ? `vital-meter-fill vital-meter-fill--${fillVariant}`
      : "vital-meter-fill",
  );
  fill.style.width = `${pct.toFixed(1)}%`;
  track.append(fill);
  row.append(head, track);
  return row;
}

export function renderConfigField(
  spec: SupervisorConfigSpec,
  state: PanelState,
  ctx: Pick<PanelTabRenderContext, "controller" | "isDisposed">,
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
      const opt = createEl(
        "option",
        undefined,
        optVal === "true" ? "开启 (true)" : "关闭 (false)",
      );
      opt.value = optVal;
      select.append(opt);
    }
    select.value = draftVal.toLowerCase() === "true" ? "true" : "false";
    select.addEventListener("change", () => {
      if (!ctx.isDisposed()) {
        ctx.controller.setConfigDraftValue(spec.key, select.value);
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
      if (!ctx.isDisposed()) {
        ctx.controller.setConfigDraftValue(spec.key, select.value);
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
      if (!ctx.isDisposed()) {
        ctx.controller.setConfigDraftValue(spec.key, input.value);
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
