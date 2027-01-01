import {
  DesktopIpcClient,
  DesktopSyncStore,
  type UnlistenFn,
} from "../../bridge";
import {
  DESKTOP_MAX_CHAT_TEXT_CHARS,
  DESKTOP_MAX_FOOD_NAME_CHARS,
  createDefaultDesktopPrefs,
  type DesktopPrefs,
  type DesktopStateSnapshot,
  type PopoverTab,
} from "../../types";
import { applyDocumentTheme, isNightHour } from "../pet/pet_controller";

export interface PopoverWindowHandle {
  dispose(): void;
}

const FOOD_PRESETS: readonly string[] = [
  "小鱼干",
  "草莓蛋糕",
  "牛肉火锅",
  "拉面",
  "冰淇淋",
  "糖葫芦",
  "西瓜",
  "星光能量",
];

interface ChatHistoryEntry {
  role: "user" | "bot" | "system";
  text: string;
}

export async function mountPopoverWindow(
  container: HTMLElement,
  ipc: DesktopIpcClient = new DesktopIpcClient(),
  signal?: AbortSignal,
): Promise<PopoverWindowHandle> {
  const syncStore = new DesktopSyncStore(ipc);
  let activeTab: PopoverTab = "chat";
  let prefs: DesktopPrefs = createDefaultDesktopPrefs();
  let snapshot: DesktopStateSnapshot | null = null;
  let sendingChat = false;
  let feeding = false;
  let feedFeedback = "";
  let disposed = false;

  let unsubSync: UnlistenFn | null = null;
  let unlistenPrefs: UnlistenFn | null = null;
  let unlistenOpen: UnlistenFn | null = null;

  const isDisposed = (): boolean => disposed || Boolean(signal?.aborted);

  const chatHistory: ChatHistoryEntry[] = [
    { role: "system", text: "轻私聊已就绪，按 Esc 可随时收起卡片" },
  ];

  const root = document.createElement("div");
  root.className = "popover-root";

  const card = document.createElement("div");
  card.className = "popover-card";

  const header = document.createElement("div");
  header.className = "popover-header";

  const tabsWrap = document.createElement("div");
  tabsWrap.className = "popover-tabs";

  const tabMeta: readonly { id: PopoverTab; label: string }[] = [
    { id: "chat", label: "轻私聊" },
    { id: "feed", label: "快捷投喂" },
    { id: "menu", label: "快捷菜单" },
  ];
  const tabButtons = new Map<PopoverTab, HTMLButtonElement>();
  for (const item of tabMeta) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "popover-tab";
    btn.textContent = item.label;
    btn.addEventListener("click", () => {
      if (isDisposed()) {
        return;
      }
      activeTab = item.id;
      renderBody();
    });
    tabButtons.set(item.id, btn);
    tabsWrap.append(btn);
  }

  const closeBtn = document.createElement("button");
  closeBtn.type = "button";
  closeBtn.className = "popover-close";
  closeBtn.title = "收起 (Esc)";
  closeBtn.textContent = "×";
  closeBtn.addEventListener("click", () => {
    if (!isDisposed()) {
      void ipc.windowClosePopover();
    }
  });

  header.append(tabsWrap, closeBtn);

  const moodBar = document.createElement("div");
  moodBar.className = "popover-mood-bar";
  moodBar.setAttribute("aria-label", "实时心情摘要");

  const body = document.createElement("div");
  body.className = "popover-body";

  card.append(header, moodBar, body);
  root.append(card);
  container.replaceChildren(root);

  function renderMoodBar(): void {
    if (isDisposed()) {
      return;
    }
    moodBar.replaceChildren();
    if (!snapshot) {
      const wait = document.createElement("span");
      wait.className = "popover-mood-wait";
      wait.textContent = "等待连接后端生命体状态…";
      moodBar.append(wait);
      return;
    }

    const modeBadge = document.createElement("span");
    modeBadge.className = "popover-mood-mode";
    modeBadge.textContent = snapshot.activity_mode;

    const metrics = document.createElement("div");
    metrics.className = "popover-mood-metrics";
    const pairs: readonly [string, number][] = [
      ["心情", snapshot.levels.mood],
      ["精力", snapshot.levels.energy],
      ["饱食", snapshot.levels.satiety],
      ["社交", snapshot.levels.social_battery],
    ];
    for (const [label, raw] of pairs) {
      const chip = document.createElement("span");
      chip.className = "popover-mood-stat";
      const lbl = document.createElement("span");
      lbl.textContent = label;
      const num = document.createElement("strong");
      num.textContent = String(
        Math.max(0, Math.min(100, Number.isFinite(raw) ? Math.round(raw) : 0)),
      );
      chip.append(lbl, num);
      metrics.append(chip);
    }

    const active = snapshot.affect.active_items[0];
    const flavorChip = document.createElement("span");
    flavorChip.className = `popover-mood-flavor popover-mood-flavor--${active?.polarity ?? "neutral"}`;
    flavorChip.textContent = active ? active.label_zh || active.flavor_id : "平稳";

    moodBar.append(modeBadge, metrics, flavorChip);
  }

  function syncTheme(): void {
    if (isDisposed()) {
      return;
    }
    const nightDim = prefs.night_dim_enabled && isNightHour();
    applyDocumentTheme(prefs.theme_mode, nightDim);
  }

  function renderTabs(): void {
    for (const [id, btn] of tabButtons.entries()) {
      btn.classList.toggle("is-active", id === activeTab);
    }
  }

  function renderBody(): void {
    if (isDisposed()) {
      return;
    }
    renderTabs();
    body.replaceChildren();

    if (activeTab === "chat") {
      renderChatTab();
    } else if (activeTab === "feed") {
      renderFeedTab();
    } else {
      renderMenuTab();
    }
  }

  function renderChatTab(): void {
    const log = document.createElement("div");
    log.className = "chat-log";
    for (const entry of chatHistory.slice(-24)) {
      const bubble = document.createElement("div");
      bubble.className = `chat-msg chat-msg--${entry.role}`;
      bubble.textContent = entry.text;
      log.append(bubble);
    }

    const form = document.createElement("form");
    form.className = "chat-form";

    const textarea = document.createElement("textarea");
    textarea.className = "chat-input";
    textarea.maxLength = DESKTOP_MAX_CHAT_TEXT_CHARS;
    textarea.placeholder = "跟桌宠聊两句… (Enter 发送，Shift+Enter 换行)";
    textarea.disabled = sendingChat;

    const footer = document.createElement("div");
    footer.className = "chat-footer";

    const counter = document.createElement("span");
    counter.className = "char-counter";
    counter.textContent = `0 / ${DESKTOP_MAX_CHAT_TEXT_CHARS}`;

    const sendBtn = document.createElement("button");
    sendBtn.type = "submit";
    sendBtn.className = "btn-primary";
    sendBtn.textContent = sendingChat ? "发送中…" : "发送";
    sendBtn.disabled = sendingChat;

    textarea.addEventListener("input", () => {
      counter.textContent = `${textarea.value.length} / ${DESKTOP_MAX_CHAT_TEXT_CHARS}`;
    });

    textarea.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter" && !ev.shiftKey) {
        ev.preventDefault();
        form.requestSubmit();
      }
    });

    form.addEventListener("submit", (ev) => {
      ev.preventDefault();
      if (isDisposed()) {
        return;
      }
      const text = textarea.value.trim();
      if (!text || sendingChat) {
        return;
      }
      void submitChat(text);
    });

    footer.append(counter, sendBtn);
    form.append(textarea, footer);
    body.append(log, form);

    log.scrollTop = log.scrollHeight;
    textarea.focus();
  }

  async function submitChat(text: string): Promise<void> {
    if (isDisposed()) {
      return;
    }
    sendingChat = true;
    chatHistory.push({ role: "user", text });
    renderBody();

    try {
      const response = await ipc.bridgeSendChat(text);
      if (isDisposed()) {
        return;
      }
      const replyLines =
        response.bubbles && response.bubbles.length > 0
          ? response.bubbles
          : response.reply_text
            ? [response.reply_text]
            : [];
      if (replyLines.length > 0) {
        for (const line of replyLines) {
          chatHistory.push({ role: "bot", text: line });
        }
      } else if (!response.ok) {
        chatHistory.push({
          role: "system",
          text: `消息状态：${response.send_status}`,
        });
      }
    } catch (err) {
      if (isDisposed()) {
        return;
      }
      chatHistory.push({
        role: "system",
        text: err instanceof Error ? err.message : "发送失败，请稍后重试",
      });
    } finally {
      sendingChat = false;
      if (!isDisposed()) {
        renderBody();
      }
    }
  }

  function renderFeedTab(): void {
    const grid = document.createElement("div");
    grid.className = "feed-grid";

    for (const food of FOOD_PRESETS) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "feed-pill";
      btn.textContent = food;
      btn.disabled = feeding;
      btn.addEventListener("click", () => {
        if (!isDisposed()) {
          void submitFeed(food);
        }
      });
      grid.append(btn);
    }

    const customForm = document.createElement("form");
    customForm.className = "feed-custom-row";

    const input = document.createElement("input");
    input.type = "text";
    input.className = "text-field";
    input.maxLength = DESKTOP_MAX_FOOD_NAME_CHARS;
    input.placeholder = "自定义投喂食物名…";
    input.disabled = feeding;

    const customBtn = document.createElement("button");
    customBtn.type = "submit";
    customBtn.className = "btn-primary";
    customBtn.textContent = feeding ? "投喂中" : "投喂";
    customBtn.disabled = feeding;

    customForm.addEventListener("submit", (ev) => {
      ev.preventDefault();
      if (isDisposed() || feeding) {
        return;
      }
      void submitFeed(input.value.trim() || undefined);
    });

    customForm.append(input, customBtn);
    body.append(grid, customForm);

    if (feedFeedback) {
      const banner = document.createElement("div");
      banner.className = "status-banner";
      banner.textContent = feedFeedback;
      body.append(banner);
    }
  }

  async function submitFeed(foodName?: string): Promise<void> {
    if (isDisposed()) {
      return;
    }
    feeding = true;
    feedFeedback = "";
    renderBody();
    try {
      const res = await ipc.bridgeFeedPet(foodName);
      if (isDisposed()) {
        return;
      }
      if (res.accepted) {
        feedFeedback = `投喂「${res.food_name}」成功：饱食度 ${Math.round(res.satiety_before)} → ${Math.round(res.satiety_after)}（${res.satiety_label}）`;
      } else {
        feedFeedback =
          res.rejected_reason === "stuffed"
            ? `已经吃撑啦（饱食度 ${Math.round(res.satiety_after)}），过会儿再喂吧`
            : `暂时不能投喂：${res.rejected_reason || "请稍后再试"}`;
      }
    } catch (err) {
      if (isDisposed()) {
        return;
      }
      feedFeedback =
        err instanceof Error ? err.message : "投喂失败，请检查后台连接";
    } finally {
      feeding = false;
      if (!isDisposed()) {
        renderBody();
      }
    }
  }

  function renderMenuTab(): void {
    const list = document.createElement("div");
    list.className = "menu-list";

    const actions: readonly { label: string; onClick: () => void }[] = [
      {
        label: prefs.docked ? "恢复桌面自由悬浮" : "切换至屏幕侧边贴边探头",
        onClick: () => {
          if (!isDisposed()) {
            void ipc.windowToggleEdgeDock(prefs.dock_side);
          }
        },
      },
      {
        label: prefs.muted ? "取消互动音效静音" : "静音互动音效",
        onClick: () => {
          if (isDisposed()) {
            return;
          }
          void ipc
            .prefsSave({ muted: !prefs.muted })
            .then((updated) => {
              if (isDisposed()) {
                return;
              }
              prefs = updated;
              renderBody();
            })
            .catch(() => {
              // Ignore save errors cleanly.
            });
        },
      },
      {
        label: "打开主人控制中心（心情与审批）",
        onClick: () => {
          if (isDisposed()) {
            return;
          }
          void ipc.windowClosePopover().finally(() => {
            if (!isDisposed()) {
              void ipc.windowOpenPanel("overview");
            }
          });
        },
      },
      {
        label: "模型与 Token 预算监控",
        onClick: () => {
          if (isDisposed()) {
            return;
          }
          void ipc.windowClosePopover().finally(() => {
            if (!isDisposed()) {
              void ipc.windowOpenPanel("models");
            }
          });
        },
      },
      {
        label: "一键隐身 / 缩为极简状态",
        onClick: () => {
          if (isDisposed()) {
            return;
          }
          void ipc.windowClosePopover().finally(() => {
            if (!isDisposed()) {
              void ipc.windowToggleStealth();
            }
          });
        },
      },
    ];

    for (const action of actions) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "menu-action";
      btn.textContent = action.label;
      btn.addEventListener("click", action.onClick);
      list.append(btn);
    }

    body.append(list);
  }

  const onKeyDown = (ev: KeyboardEvent): void => {
    if (isDisposed()) {
      return;
    }
    if (ev.key === "Escape") {
      ev.preventDefault();
      void ipc.windowClosePopover();
    }
  };

  function cleanup(): void {
    if (disposed) {
      return;
    }
    disposed = true;
    signal?.removeEventListener("abort", cleanup);
    if (typeof window !== "undefined") {
      window.removeEventListener("keydown", onKeyDown);
    }
    unsubSync?.();
    unsubSync = null;
    unlistenPrefs?.();
    unlistenPrefs = null;
    unlistenOpen?.();
    unlistenOpen = null;
    syncStore.stop();
  }

  if (isDisposed()) {
    cleanup();
    return { dispose: cleanup };
  }
  signal?.addEventListener("abort", cleanup, { once: true });

  if (typeof window !== "undefined") {
    window.addEventListener("keydown", onKeyDown);
  }

  try {
    prefs = await ipc.prefsLoad();
  } catch {
    prefs = createDefaultDesktopPrefs();
  }
  if (isDisposed()) {
    cleanup();
    return { dispose: cleanup };
  }
  syncTheme();
  renderMoodBar();
  renderBody();

  unsubSync = syncStore.subscribe((state) => {
    if (isDisposed()) {
      return;
    }
    snapshot = state.snapshot;
    renderMoodBar();
    if (activeTab === "menu") {
      renderBody();
    }
  });

  const prefsUnsub = await ipc.onPrefsChanged((nextPrefs) => {
    if (isDisposed()) {
      return;
    }
    prefs = nextPrefs;
    syncTheme();
    if (activeTab === "menu") {
      renderBody();
    }
  });
  if (isDisposed()) {
    prefsUnsub();
    cleanup();
    return { dispose: cleanup };
  }
  unlistenPrefs = prefsUnsub;

  const openUnsub = await ipc.onPopoverOpen((payload) => {
    if (isDisposed()) {
      return;
    }
    if (payload.tab) {
      activeTab = payload.tab;
    }
    renderBody();
  });
  if (isDisposed()) {
    openUnsub();
    cleanup();
    return { dispose: cleanup };
  }
  unlistenOpen = openUnsub;

  await syncStore.start();
  if (isDisposed()) {
    cleanup();
    return { dispose: cleanup };
  }

  return {
    dispose: cleanup,
  };
}
