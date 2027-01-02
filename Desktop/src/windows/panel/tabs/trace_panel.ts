import type { TurnTraceItem, TurnTraceSourceEntry } from "../../../types";
import type { PanelState } from "../panel_controller";
import {
  createBanner,
  createEl,
  createKvRow,
  createPill,
  formatUnixTimestamp,
  type PanelTabRenderContext,
} from "../ui_kit";

const SESSION_KIND_LABELS: Readonly<Record<string, string>> = {
  owner_private: "主人私聊",
  private: "私聊",
  group: "群聊",
  public_feed: "公域动态",
  public_thread: "公域评论",
  desktop: "桌宠私聊",
};

const SOURCE_LABELS: Readonly<Record<string, string>> = {
  lore: "设定 Lore",
  memes: "热梗 Memes",
  timeline: "时间线",
  changelog: "更新日志",
  deep_memories: "深度记忆",
  self_knowledge: "自我知识",
  owner_memory: "主人记忆",
  skill: "技能",
  web_search: "联网搜索",
  stickers: "表情包",
};

function outcomePillVariant(
  outcome: string,
): "success" | "warn" | "danger" | "info" {
  switch (outcome.toUpperCase()) {
    case "SENT":
      return "success";
    case "PASS":
      return "info";
    case "UNCONFIRMED":
    case "SKIPPED":
      return "warn";
    case "FAILED":
      return "danger";
    default:
      return "info";
  }
}

function formatMs(val: number | null | undefined): string {
  if (typeof val !== "number" || !Number.isFinite(val)) {
    return "0 ms";
  }
  return `${val.toFixed(val < 10 ? 1 : 0)} ms`;
}

function formatSourceSummary(
  name: string,
  entry: TurnTraceSourceEntry | undefined,
): HTMLDivElement {
  const row = createEl("div", "trace-source-item");
  const injected = Boolean(entry?.injected);
  const label = SOURCE_LABELS[name] ?? name;
  const count = Number(entry?.count ?? 0);
  const chars = Number(entry?.chars ?? 0);
  const ids =
    Array.isArray(entry?.ids) && entry.ids.length > 0
      ? ` · ID [${entry.ids.join(", ")}]`
      : "";

  row.append(
    createEl("span", "trace-source-name", label),
    createPill(injected ? "已注入" : "未注入", injected ? "success" : undefined),
    createEl(
      "span",
      "trace-source-stat",
      `${count} 项 / ${chars} 字${ids}`,
    ),
  );
  return row;
}

function renderTraceDetail(trace: TurnTraceItem): HTMLDivElement {
  const detail = createEl("div", "trace-detail");
  const grid = createEl("div", "trace-detail-grid");

  // 1. Meta & Trigger
  const metaBlock = createEl("div", "trace-detail-block");
  metaBlock.append(createEl("h4", "trace-detail-title", "元信息与触发"));
  const metaList = createEl("div", "kv-list");
  metaList.append(
    createKvRow("Trace ID", trace.trace_id),
    createKvRow("Boot ID", trace.boot_id || "—"),
    createKvRow("Scope Hash", trace.scope_ref || "—"),
    createKvRow("平台 / 渠道", `${trace.platform} · ${SESSION_KIND_LABELS[trace.session_kind] ?? trace.session_kind}`),
    createKvRow("触发类型", trace.trigger_kind || "unknown"),
    createKvRow(
      "标志位",
      `direct=${trace.is_direct ? "是" : "否"} · followup=${trace.is_followup ? "是" : "否"} · 聚合=${trace.burst_count} · 含图=${trace.has_images ? "是" : "否"}`,
    ),
  );
  metaBlock.append(metaList);
  grid.append(metaBlock);

  // 2. Stage Timings
  const timeBlock = createEl("div", "trace-detail-block");
  timeBlock.append(createEl("h4", "trace-detail-title", "阶段耗时"));
  const timeList = createEl("div", "kv-list");
  timeList.append(
    createKvRow("感知 Perceive", formatMs(trace.perceive_ms)),
    createKvRow("认知 Cognition", formatMs(trace.cognition_ms)),
    createKvRow("规划 Plan", formatMs(trace.plan_ms)),
    createKvRow("模型 Model", formatMs(trace.model_ms)),
    createKvRow("出站 Delivery", formatMs(trace.delivery_ms)),
    createKvRow("总耗时 Total", formatMs(trace.total_ms)),
  );
  timeBlock.append(timeList);
  grid.append(timeBlock);

  // 3. Mood & Affect
  const affectBlock = createEl("div", "trace-detail-block");
  affectBlock.append(createEl("h4", "trace-detail-title", "情绪与状态"));
  const affectList = createEl("div", "kv-list");
  const topAffectsText =
    Array.isArray(trace.top_affects) && trace.top_affects.length > 0
      ? trace.top_affects
          .map((a) => `${a.label} (${Math.round(a.intensity * 100)}%)`)
          .join(" / ")
      : "无活跃情绪味道";
  affectList.append(
    createKvRow("活动模式", trace.activity_mode || "unknown"),
    createKvRow("Top-2 情绪", topAffectsText),
    createKvRow("情绪提示 ID", trace.affect_cue_id || "—"),
    createKvRow(
      "水位 (快/慢/精力)",
      `${trace.mood_fast} / ${trace.mood_slow} / ${trace.energy}`,
    ),
  );
  affectBlock.append(affectList);
  grid.append(affectBlock);

  // 4. Expression Plan & Prefix
  const planBlock = createEl("div", "trace-detail-block");
  planBlock.append(createEl("h4", "trace-detail-title", "表达规划与前缀校验"));
  const planList = createEl("div", "kv-list");
  planList.append(
    createKvRow("思考档位", trace.thinking_level || "默认"),
    createKvRow("长度预算 / 拆泡", `${trace.length_budget} · 最多 ${trace.max_bubbles} 泡`),
    createKvRow("允许沉默 PASS", trace.allow_pass ? "是" : "否"),
    createKvRow(
      "动态尾字符数",
      `${trace.dynamic_tail_chars} 字 (${trace.within_cap ? "预算内" : "已截断"})`,
    ),
    createKvRow("固定前缀 SHA-12", trace.fixed_prefix_sha12 || "—"),
  );
  planBlock.append(planList);
  grid.append(planBlock);

  // 5. Execution, Outbound & Privacy
  const execBlock = createEl("div", "trace-detail-block");
  execBlock.append(createEl("h4", "trace-detail-title", "执行、出站与隐私"));
  const execList = createEl("div", "kv-list");
  const toolsText =
    Array.isArray(trace.tool_calls) && trace.tool_calls.length > 0
      ? trace.tool_calls.map((tc) => `${tc.tool}:${tc.decision}`).join(", ")
      : "无工具调用";
  execList.append(
    createKvRow(
      "模型路由",
      `${trace.provider_slot || "—"} / ${trace.route_name || "—"}${trace.fallback_used ? " (已故障转移)" : ""}`,
    ),
    createKvRow("Token (输入/输出)", `${trace.tokens_in} / ${trace.tokens_out}`),
    createKvRow("工具裁决", toolsText),
    createKvRow("结构化失败", trace.structured_failure || "无"),
    createKvRow(
      "出站结果",
      `${trace.send_outcome} · ${trace.bubbles} 泡 · 表情=${trace.sticker_sent ? "是" : "否"}`,
    ),
    createKvRow(
      "公域与隐私门禁",
      `公域=${trace.is_public_channel ? "是" : "否"} · 校验=${trace.privacy_check_ok ? "通过" : "异常"} · Gate2剥离=${trace.gate2_stripped}`,
    ),
  );
  execBlock.append(execList);
  grid.append(execBlock);

  // 6. Cognition Sources
  const srcBlock = createEl("div", "trace-detail-block");
  srcBlock.append(createEl("h4", "trace-detail-title", "认知来源（零内容统计）"));
  const srcMeta = createEl(
    "div",
    "panel-card-sub",
    `去重移除=${trace.dedup_removed} · 技能=${trace.skill_name || "无"} · 联网=${trace.web_search_reason || "未触发"}`,
  );
  srcBlock.append(srcMeta);
  const srcList = createEl("div", "trace-source-list");
  const sourcesMap = trace.sources ?? {};
  const orderedKeys = [
    ...Object.keys(SOURCE_LABELS),
    ...Object.keys(sourcesMap).filter((k) => !(k in SOURCE_LABELS)),
  ];
  for (const key of orderedKeys) {
    if (key in sourcesMap) {
      srcList.append(formatSourceSummary(key, sourcesMap[key]));
    }
  }
  srcBlock.append(srcList);
  grid.append(srcBlock);

  detail.append(grid);
  return detail;
}

export function renderTurnTraceSection(
  state: PanelState,
  ctx: PanelTabRenderContext,
): void {
  const card = createEl("section", "panel-card");
  card.dataset.section = "turn-trace";

  const head = createEl("div", "panel-card-head");
  const titleWrap = createEl("div", "trace-head-left");
  titleWrap.append(
    createEl("h3", "panel-card-title", "单轮决策追踪（Turn Trace · 只读）"),
    state.turnTracesEnabled
      ? createPill(`已开启 · ${state.turnTraces.length} 条`, "success")
      : createPill("默认关闭", "info"),
  );

  const refreshBtn = createEl(
    "button",
    "panel-btn",
    state.turnTracesLoading ? "刷新中…" : "刷新追踪",
  );
  refreshBtn.type = "button";
  refreshBtn.disabled = state.turnTracesLoading;
  refreshBtn.addEventListener("click", () => {
    if (!ctx.isDisposed()) {
      void ctx.controller.refreshTurnTraces();
    }
  });
  head.append(titleWrap, refreshBtn);
  card.append(head);

  card.append(
    createEl(
      "p",
      "panel-card-sub",
      "仅驻留内存环形缓冲，严格零正文与零原始 ID，仅展示阶段耗时、认知来源统计、规划与门禁指标。",
    ),
  );

  if (state.turnTracesError) {
    card.append(
      createBanner({
        tone: "error",
        text: `获取决策追踪失败：${state.turnTracesError}`,
      }),
    );
  }

  if (!state.turnTracesEnabled) {
    card.append(
      createEl(
        "div",
        "panel-empty",
        "单轮决策追踪当前处于关闭状态（零分配、零开销）。如需排查单轮决策链，请在核心配置中开启 ENABLE_TURN_TRACE=true（支持热重载），重启后缓冲自动清空。",
      ),
    );
    ctx.main.append(card);
    return;
  }

  if (state.turnTraces.length === 0) {
    card.append(
      createEl(
        "div",
        "panel-empty",
        state.turnTracesLoading
          ? "正在拉取内存决策追踪…"
          : "追踪已开启，暂无记录；收到新对话轮次后将实时推送摘要并自动刷新。",
      ),
    );
    ctx.main.append(card);
    return;
  }

  const list = createEl("div", "trace-list");
  for (const trace of state.turnTraces) {
    const isExpanded = state.selectedTraceId === trace.trace_id;
    const item = createEl(
      "div",
      isExpanded ? "trace-item is-expanded" : "trace-item",
    );
    item.dataset.traceId = trace.trace_id;

    const rowBtn = createEl("button", "trace-row-btn");
    rowBtn.type = "button";
    rowBtn.setAttribute("aria-expanded", String(isExpanded));
    rowBtn.addEventListener("click", () => {
      if (!ctx.isDisposed()) {
        ctx.controller.toggleSelectedTrace(trace.trace_id);
      }
    });

    const rowLeft = createEl("div", "trace-row-left");
    rowLeft.append(
      createEl("span", "trace-seq", `#${trace.seq}`),
      createEl("span", "trace-time", formatUnixTimestamp(trace.started_at)),
      createPill(
        SESSION_KIND_LABELS[trace.session_kind] ?? trace.session_kind,
        trace.is_public_channel ? "warn" : "info",
      ),
      createPill(trace.send_outcome, outcomePillVariant(trace.send_outcome)),
    );
    if (!trace.privacy_check_ok || trace.gate2_stripped > 0) {
      rowLeft.append(createPill(`Gate2:${trace.gate2_stripped}`, "danger"));
    }
    if (trace.structured_failure) {
      rowLeft.append(createPill(trace.structured_failure, "danger"));
    }

    const rowRight = createEl("div", "trace-row-right");
    rowRight.append(
      createEl("span", "trace-metric", formatMs(trace.total_ms)),
      createEl(
        "span",
        "trace-metric",
        `${trace.tokens_in}/${trace.tokens_out} tok`,
      ),
      createEl("span", "trace-chevron", isExpanded ? "收起 ▴" : "详情 ▾"),
    );

    rowBtn.append(rowLeft, rowRight);
    item.append(rowBtn);

    if (isExpanded) {
      item.append(renderTraceDetail(trace));
    }

    list.append(item);
  }

  card.append(list);
  ctx.main.append(card);
}
