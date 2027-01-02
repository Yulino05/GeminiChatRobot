import {
  POMODORO_PRESETS,
  emitPetWindowCue,
  formatPomodoroClock,
  getPomodoroRemainingSec,
  pausePomodoroState,
  resumePomodoroState,
  savePomodoroState,
  startPomodoroState,
  stopPomodoroState,
  type PomodoroState,
} from "../../../bridge";
import type { PanelState } from "../panel_controller";
import {
  createBanner,
  createEl,
  createMeter,
  createPill,
  type PanelTabRenderContext,
} from "../ui_kit";

const QUICK_FEED_ITEMS: readonly { name: string; tag: string }[] = [
  { name: "小鱼干", tag: "+饱食 · 经典" },
  { name: "小零食", tag: "+心情 · 解馋" },
  { name: "抹茶甜点", tag: "+精力 · 提神" },
  { name: "星光饼干", tag: "+全项 · 稀有" },
];

export interface InteractTabRenderer {
  render(state: PanelState): void;
  clearPomodoroHost(): void;
  refreshPomodoroCard(): void;
}

export function createInteractTabRenderer(
  ctx: PanelTabRenderContext,
  getPomoState: () => PomodoroState,
  setPomoState: (next: PomodoroState) => void,
): InteractTabRenderer {
  let quickChatBusy = false;
  let quickFeedBusy = false;
  let quickInteractStatus = "输入消息按 Enter 发送，回复直接显示在桌宠头顶";
  let pomoCardHost: HTMLElement | null = null;

  function renderPomodoroCardBody(card: HTMLElement): void {
    const pomoState = getPomoState();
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
        if (ctx.isDisposed()) {
          return;
        }
        const cur = getPomoState();
        const next = isRunning
          ? pausePomodoroState(cur)
          : resumePomodoroState(cur);
        setPomoState(next);
        savePomodoroState(next);
        renderPomodoroCardBody(card);
      });

      const stopBtn = createEl("button", "panel-btn", "停止");
      stopBtn.type = "button";
      stopBtn.addEventListener("click", () => {
        if (ctx.isDisposed()) {
          return;
        }
        const next = stopPomodoroState();
        setPomoState(next);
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
          if (ctx.isDisposed()) {
            return;
          }
          const next = startPomodoroState(breakPreset);
          setPomoState(next);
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
        if (ctx.isDisposed()) {
          return;
        }
        const next = startPomodoroState(preset);
        setPomoState(next);
        savePomodoroState(next);
        renderPomodoroCardBody(card);
      });
      presetGrid.append(btn);
    }
    bodyNodes.push(presetGrid);
    card.replaceChildren(...bodyNodes);
  }

  function render(state: PanelState): void {
    const snap = state.sync.snapshot;
    if (!state.sync.connected) {
      ctx.main.append(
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
      createPill(
        snap ? `${snap.activity_mode} · 心情 ${Math.round(snap.levels.mood)}` : "等待同步",
        "info",
      ),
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
      if (ctx.isDisposed() || quickChatBusy) {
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
      void ctx.ipc
        .bridgeSendChat(text)
        .then((res) => {
          if (ctx.isDisposed()) {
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
          if (!ctx.isDisposed()) {
            quickInteractStatus = "发送失败，请确认核心桥接在线";
            statusHint.textContent = quickInteractStatus;
          }
        })
        .finally(() => {
          quickChatBusy = false;
          if (!ctx.isDisposed()) {
            chatInput.disabled = !ctx.controller.getState().sync.connected;
            sendBtn.disabled = !ctx.controller.getState().sync.connected;
            sendBtn.textContent = "发送";
          }
        });
    });
    chatForm.append(chatInput, sendBtn);
    interactCard.append(interactHead, chatForm, statusHint);
    ctx.main.append(interactCard);

    const feedCard = createEl("section", "panel-card");
    const feedHead = createEl("div", "panel-card-head");
    const feedHeadRight = createEl("div", "panel-actions-row");
    const randomPlayBtn = createEl("button", "panel-btn", "随机玩一个");
    randomPlayBtn.type = "button";
    randomPlayBtn.title = "0-Token 随机表演一个小玩意动作";
    randomPlayBtn.addEventListener("click", () => {
      if (ctx.isDisposed()) {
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
        if (ctx.isDisposed() || quickFeedBusy) {
          return;
        }
        quickFeedBusy = true;
        btn.disabled = true;
        statusHint.textContent = `正在投喂「${item.name}」…`;
        void ctx.ipc
          .bridgeFeedPet(item.name)
          .then((res) => {
            if (ctx.isDisposed()) {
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
            if (!ctx.isDisposed()) {
              quickInteractStatus = "投喂请求失败，请检查桥接状态";
              statusHint.textContent = quickInteractStatus;
            }
          })
          .finally(() => {
            quickFeedBusy = false;
            if (!ctx.isDisposed()) {
              btn.disabled = !ctx.controller.getState().sync.connected;
            }
          });
      });
      supplyGrid.append(btn);
    }
    feedCard.append(feedHead, supplyGrid);
    ctx.main.append(feedCard);

    // Compact 0-Token Pomodoro Card (updates locally without stealing chat input focus)
    const pomoCard = createEl("section", "panel-card");
    pomoCardHost = pomoCard;
    renderPomodoroCardBody(pomoCard);
    ctx.main.append(pomoCard);
  }

  return {
    render,
    clearPomodoroHost() {
      pomoCardHost = null;
    },
    refreshPomodoroCard() {
      if (pomoCardHost) {
        renderPomodoroCardBody(pomoCardHost);
      }
    },
  };
}
