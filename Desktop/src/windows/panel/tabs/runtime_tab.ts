import type { SupervisorLogStreamFilter } from "../../../bridge/supervisor_client";
import type { DesktopDoctorCheckView } from "../../../types";
import type { PanelState } from "../panel_controller";
import {
  MODEL_CONFIG_KEYS,
  createBanner,
  createEl,
  createPill,
  formatUnixTimestamp,
  renderConfigField,
  type PanelTabRenderContext,
} from "../ui_kit";
import { renderTurnTraceSection } from "./trace_panel";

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

export function renderRuntimeConfigSection(
  state: PanelState,
  ctx: PanelTabRenderContext,
): void {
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
    if (!ctx.isDisposed()) {
      void ctx.controller.refreshConfigAndStatus();
    }
  });
  actions.append(refreshBtn);
  header.append(titles, actions);
  ctx.main.append(header);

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
      if (!ctx.isDisposed()) {
        void ctx.controller.recoverFailedCore();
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
    procMeta.append(
      createEl("span", "panel-card-sub", "Supervisor 未就绪时无法执行进程操作。"),
    );
  }

  const procBtns = createEl("div", "panel-actions-row");
  const startBtn = createEl("button", "panel-btn panel-btn--success", "启动核心");
  startBtn.type = "button";
  startBtn.disabled = !st || state.supervisorBusy || isRunning || isFailed;
  startBtn.addEventListener("click", () => {
    if (!ctx.isDisposed()) {
      void ctx.controller.startCore();
    }
  });

  const stopBtn = createEl("button", "panel-btn", "停止核心");
  stopBtn.type = "button";
  stopBtn.disabled = !st || state.supervisorBusy || st.state === "STOPPED";
  stopBtn.addEventListener("click", () => {
    if (!ctx.isDisposed()) {
      void ctx.controller.stopCore();
    }
  });

  const restartBtn = createEl("button", "panel-btn panel-btn--primary", "重启核心");
  restartBtn.type = "button";
  restartBtn.disabled = !st || state.supervisorBusy;
  restartBtn.addEventListener("click", () => {
    if (!ctx.isDisposed()) {
      void ctx.controller.restartCore();
    }
  });

  procBtns.append(startBtn, stopBtn, restartBtn);
  procBar.append(procMeta, procBtns);
  procCard.append(procBar);
  ctx.main.append(procCard);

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
    if (!ctx.isDisposed()) {
      ctx.controller.setActiveTab("models");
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
        if (!ctx.isDisposed()) {
          void ctx.controller.restartCore();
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
  for (const spec of runtimeSpecs) {
    grid.append(renderConfigField(spec, state, ctx));
  }

  const formActions = createEl("div", "panel-actions-row");
  formActions.style.marginTop = "12px";
  formActions.style.justifyContent = "flex-end";

  const resetBtn = createEl("button", "panel-btn", "重置未保存修改");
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
    state.configSaving ? "保存中…" : "保存白名单配置",
  );
  saveBtn.type = "submit";
  saveBtn.disabled = state.configSaving;

  formActions.append(resetBtn, saveBtn);
  form.append(grid, formActions);
  cfgCard.append(form);
  ctx.main.append(cfgCard);
}

export function renderRuntimeLogsSection(
  state: PanelState,
  ctx: PanelTabRenderContext,
): void {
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
  ctx.main.append(header);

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
    if (!ctx.isDisposed()) {
      ctx.controller.setLogAutoPoll(autoPollInput.checked);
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
    if (!ctx.isDisposed()) {
      void ctx.controller.refreshLogs();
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
      if (!ctx.isDisposed()) {
        ctx.controller.setLogStreamFilter(f.id);
      }
    });
    pills.append(pill);
  }

  const logOutputHost = createEl("div");
  const renderLogOutput = (currentState: PanelState): void => {
    logOutputHost.replaceChildren();
    const filteredLogs = ctx.controller.getFilteredLogs();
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
    if (!ctx.isDisposed()) {
      ctx.controller.setLogKeyword(searchInput.value);
      renderLogOutput(ctx.controller.getState());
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
  ctx.main.append(logCard);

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
    if (!ctx.isDisposed()) {
      void ctx.controller.refreshDoctor();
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

  ctx.main.append(docCard);

  // Read-only Turn Trace Sub-section
  renderTurnTraceSection(state, ctx);
}
