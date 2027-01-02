import { emitPetWindowCue } from "../../../bridge";
import type { PanelState } from "../panel_controller";
import {
  MODEL_CONFIG_KEYS,
  createBanner,
  createEl,
  createKvRow,
  createMeter,
  createPill,
  formatUnixTimestamp,
  renderConfigField,
  type PanelTabRenderContext,
} from "../ui_kit";

export function renderModelsTab(
  state: PanelState,
  ctx: PanelTabRenderContext,
): void {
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
    if (!ctx.isDisposed()) {
      void Promise.all([
        ctx.controller.manualResync(),
        ctx.controller.refreshConfigAndStatus(),
      ]);
    }
  });
  actions.append(refreshBtn);
  header.append(titles, actions);
  ctx.main.append(header);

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
    if (!ctx.isDisposed()) {
      emitPetWindowCue({ kind: "budget_check", ratio });
    }
  });
  if (ctx.getLastObservedTab() !== "models") {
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
  ctx.main.append(topGrid);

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
        if (!ctx.isDisposed()) {
          void ctx.controller.restartCore();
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
    ctx.main.append(cfgCard);
    return;
  }

  const form = createEl("form");
  form.addEventListener("submit", (ev) => {
    ev.preventDefault();
    if (!ctx.isDisposed()) {
      void ctx.controller.saveConfig();
    }
  });

  const grid = createEl("div", "config-form-grid");
  for (const spec of modelSpecs) {
    grid.append(renderConfigField(spec, state, ctx));
  }

  const formActions = createEl("div", "panel-actions-row");
  formActions.style.marginTop = "12px";
  formActions.style.justifyContent = "flex-end";

  const resetBtn = createEl("button", "panel-btn", "重置修改");
  resetBtn.type = "button";
  resetBtn.disabled = state.configSaving;
  resetBtn.addEventListener("click", () => {
    if (!ctx.isDisposed()) {
      ctx.controller.resetConfigDraft();
      ctx.forceRerenderMain();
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
  ctx.main.append(cfgCard);
}
