import { emitPetWindowCue } from "../../../bridge";
import type {
  DesktopMemoryCandidateView,
  MemoryConflictStatus,
  MemorySourceKind,
} from "../../../types";
import type { PanelState } from "../panel_controller";
import {
  createBanner,
  createEl,
  createPill,
  formatTtlUntil,
  formatUnixTimestamp,
  type PanelTabRenderContext,
} from "../ui_kit";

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

function renderMemoryCard(
  item: DesktopMemoryCandidateView,
  busy: boolean,
  ctx: PanelTabRenderContext,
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
    if (!ctx.isDisposed()) {
      void ctx.controller.rejectMemory(item.candidate_id);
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
    if (!ctx.isDisposed()) {
      void ctx.controller.approveMemory(item.candidate_id).then((res) => {
        if (res?.ok && !ctx.isDisposed()) {
          emitPetWindowCue({ kind: "memory_approved" });
        }
      });
    }
  });

  actions.append(rejectBtn, approveBtn);
  card.append(top, summary, meta, actions);
  return card;
}

export function renderMemoryTab(
  state: PanelState,
  ctx: PanelTabRenderContext,
): void {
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
    if (!ctx.isDisposed()) {
      void ctx.controller.refreshMemories();
    }
  });
  actions.append(refreshBtn);
  header.append(titles, actions);
  ctx.main.append(header);

  if (state.memoryBanner) {
    ctx.main.append(createBanner(state.memoryBanner));
  }

  if (state.memoriesError) {
    ctx.main.append(
      createBanner({
        tone: "error",
        text: `读取待审批记忆失败：${state.memoriesError}`,
      }),
    );
  }

  if (state.memories.length === 0) {
    ctx.main.append(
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
    list.append(
      renderMemoryCard(
        item,
        state.memoryInFlightIds.includes(item.candidate_id),
        ctx,
      ),
    );
  }
  ctx.main.append(list);
}
