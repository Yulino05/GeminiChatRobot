import type { DesktopAffectItemView } from "../../../types";
import type { PanelState } from "../panel_controller";
import {
  createBanner,
  createEl,
  createKvRow,
  createMeter,
  createPill,
  formatDurationSeconds,
  formatUnixTimestamp,
  type PanelTabRenderContext,
} from "../ui_kit";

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

export function renderMoodTab(
  state: PanelState,
  ctx: PanelTabRenderContext,
): void {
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
    if (!ctx.isDisposed()) {
      void ctx.controller.manualResync();
    }
  });
  actions.append(resyncBtn);
  header.append(titles, actions);
  ctx.main.append(header);

  if (!state.sync.connected) {
    ctx.main.append(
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
    ctx.main.append(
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
  ctx.main.append(topGrid);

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
  ctx.main.append(wakeCard);
}
