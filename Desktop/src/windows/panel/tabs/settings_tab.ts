import type { EdgeDockSide, ThemeMode } from "../../../types";
import type { PanelState } from "../panel_controller";
import { createBanner, createEl, type PanelTabRenderContext } from "../ui_kit";

function createSettingsRow(
  title: string,
  desc: string,
): { row: HTMLDivElement; control: HTMLDivElement } {
  const row = createEl("div", "settings-row");
  const info = createEl("div", "settings-row-info");
  info.append(
    createEl("span", "settings-row-title", title),
    createEl("span", "settings-row-desc", desc),
  );
  const control = createEl("div", "settings-control");
  row.append(info, control);
  return { row, control };
}

function createBooleanSettingRow(
  title: string,
  desc: string,
  checked: boolean,
  disabled: boolean,
  isDisposed: () => boolean,
  onChange: (next: boolean) => void,
): HTMLDivElement {
  const { row, control } = createSettingsRow(title, desc);
  const toggle = createEl("input");
  toggle.type = "checkbox";
  toggle.checked = checked;
  toggle.disabled = disabled;
  toggle.addEventListener("change", () => {
    if (!isDisposed()) {
      onChange(toggle.checked);
    }
  });
  control.append(toggle, createEl("span", "kv-label", checked ? "已开启" : "已关闭"));
  return row;
}

export function renderSettingsTab(
  state: PanelState,
  ctx: PanelTabRenderContext,
): void {
  const header = createEl("div", "panel-header");
  const titles = createEl("div");
  titles.append(
    createEl("h2", undefined, "桌面端本地设置"),
    createEl(
      "p",
      "panel-header-desc",
      "管理桌宠素材包、全局隐身热键、全屏暂停、贴边方向、音量缩放与主题显示。",
    ),
  );
  header.append(titles);
  ctx.main.append(header);

  ctx.main.append(
    createBanner({
      tone: "info",
      text: "此处所有修改仅保存在桌面端本地 prefs.json，仅影响桌面陪伴外观与交互，绝不会改写任何后端配置。",
    }),
  );

  if (state.settingsBanner) {
    ctx.main.append(createBanner(state.settingsBanner));
  }

  const card = createEl("section", "panel-card");

  // 1. Asset pack selector
  const packRow = createSettingsRow(
    "本地素材包",
    "切换桌宠使用的离线素材包（支持默认猫娘包与内置静态降级包）。",
  );
  const packSelect = createEl("select", "panel-select");
  packSelect.style.minWidth = "180px";
  for (const packId of state.availablePacks) {
    const label =
      packId === "fallback_static"
        ? "fallback_static（内置极简静态包）"
        : packId === "catgirl_default"
          ? "catgirl_default（默认猫娘陪伴包）"
          : packId;
    const opt = createEl("option", undefined, label);
    opt.value = packId;
    packSelect.append(opt);
  }
  packSelect.value = state.prefs.pack_id;
  packSelect.disabled = state.settingsSaving;
  packSelect.addEventListener("change", () => {
    if (!ctx.isDisposed()) {
      void ctx.controller.saveLocalPrefs({ pack_id: packSelect.value });
    }
  });
  packRow.control.append(packSelect);
  card.append(packRow.row);

  // 2. Stealth hotkey
  const hotkeyRow = createSettingsRow(
    "一键隐身全局热键",
    "随时快速隐藏/恢复桌宠；若新热键与系统冲突将自动回滚保留原热键。",
  );
  const hotkeyInput = createEl("input", "panel-input");
  hotkeyInput.type = "text";
  hotkeyInput.style.width = "160px";
  hotkeyInput.value = state.prefs.stealth_hotkey;
  hotkeyInput.disabled = state.settingsSaving;
  const hotkeySaveBtn = createEl("button", "panel-btn panel-btn--primary", "应用热键");
  hotkeySaveBtn.type = "button";
  hotkeySaveBtn.disabled = state.settingsSaving;
  hotkeySaveBtn.addEventListener("click", () => {
    if (!ctx.isDisposed()) {
      const nextKey = hotkeyInput.value.trim();
      if (nextKey) {
        void ctx.controller.saveLocalPrefs({ stealth_hotkey: nextKey });
      }
    }
  });
  hotkeyRow.control.append(hotkeyInput, hotkeySaveBtn);
  card.append(hotkeyRow.row);

  // 3. Fullscreen auto-pause
  card.append(
    createBooleanSettingRow(
      "全屏应用自动暂停渲染",
      "检测到全屏游戏、会议或视频播放时自动暂停动画与音效以节省资源。",
      state.prefs.auto_pause_fullscreen,
      state.settingsSaving,
      ctx.isDisposed,
      (checked) => void ctx.controller.saveLocalPrefs({ auto_pause_fullscreen: checked }),
    ),
  );

  // 4. DND
  card.append(
    createBooleanSettingRow(
      "勿扰模式 (DND)",
      "开启后静默桌宠气泡与提示音效，专注不被打扰。",
      state.prefs.dnd_enabled,
      state.settingsSaving,
      ctx.isDisposed,
      (checked) => void ctx.controller.saveLocalPrefs({ dnd_enabled: checked }),
    ),
  );

  // 5. Edge Dock side + toggle
  const dockRow = createSettingsRow(
    "屏幕侧边贴边方向",
    state.prefs.docked ? "当前处于贴边探头状态。" : "当前处于桌面自由悬浮状态。",
  );
  const dockSelect = createEl("select", "panel-select");
  dockSelect.style.width = "110px";
  for (const side of [
    { v: "left", l: "贴靠左侧" },
    { v: "right", l: "贴靠右侧" },
  ] as const) {
    const opt = createEl("option", undefined, side.l);
    opt.value = side.v;
    dockSelect.append(opt);
  }
  dockSelect.value = state.prefs.dock_side;
  dockSelect.disabled = state.settingsSaving;
  dockSelect.addEventListener("change", () => {
    if (!ctx.isDisposed()) {
      const side = dockSelect.value as EdgeDockSide;
      void ctx.controller.saveLocalPrefs({ dock_side: side });
    }
  });
  const dockToggleBtn = createEl(
    "button",
    "panel-btn",
    state.prefs.docked ? "取消贴边" : "立即贴边探头",
  );
  dockToggleBtn.type = "button";
  dockToggleBtn.disabled = state.settingsSaving;
  dockToggleBtn.addEventListener("click", () => {
    if (!ctx.isDisposed()) {
      void ctx.controller.toggleEdgeDock(dockSelect.value as EdgeDockSide);
    }
  });
  dockRow.control.append(dockSelect, dockToggleBtn);
  card.append(dockRow.row);

  // 6. Mute
  card.append(
    createBooleanSettingRow(
      "互动音效静音",
      "静音抚摸、投喂、情绪反馈等本地互动提示音。",
      state.prefs.muted,
      state.settingsSaving,
      ctx.isDisposed,
      (checked) => void ctx.controller.saveLocalPrefs({ muted: checked }),
    ),
  );

  // 7. Scale slider (0.5..=2.0)
  const scaleRow = createSettingsRow(
    "桌宠缩放比例",
    "调节桌宠渲染大小（范围 0.50x ~ 2.00x）。",
  );
  const scaleWrap = createEl("div", "settings-range-wrap");
  const scaleRange = createEl("input");
  scaleRange.type = "range";
  scaleRange.min = "0.5";
  scaleRange.max = "2.0";
  scaleRange.step = "0.05";
  scaleRange.value = String(state.prefs.scale);
  scaleRange.disabled = state.settingsSaving;
  const scaleLabel = createEl("span", "panel-pill", `${state.prefs.scale.toFixed(2)}x`);
  scaleRange.addEventListener("input", () => {
    scaleLabel.textContent = `${Number(scaleRange.value).toFixed(2)}x`;
  });
  scaleRange.addEventListener("change", () => {
    if (!ctx.isDisposed()) {
      const nextScale = Number(scaleRange.value);
      if (Number.isFinite(nextScale)) {
        void ctx.controller.saveLocalPrefs({ scale: nextScale });
      }
    }
  });
  scaleWrap.append(scaleRange, scaleLabel);
  scaleRow.control.append(scaleWrap);
  card.append(scaleRow.row);

  // 8. Theme Mode
  const themeRow = createSettingsRow(
    "星光主题模式",
    "跟随系统或强制切换暖色浅色 / 柔光深色双主题。",
  );
  const themeSelect = createEl("select", "panel-select");
  themeSelect.style.width = "140px";
  for (const mode of [
    { v: "system", l: "跟随系统" },
    { v: "light", l: "暖色浅色" },
    { v: "dark", l: "柔光深色" },
  ] as const) {
    const opt = createEl("option", undefined, mode.l);
    opt.value = mode.v;
    themeSelect.append(opt);
  }
  themeSelect.value = state.prefs.theme_mode;
  themeSelect.disabled = state.settingsSaving;
  themeSelect.addEventListener("change", () => {
    if (!ctx.isDisposed()) {
      void ctx.controller.saveLocalPrefs({
        theme_mode: themeSelect.value as ThemeMode,
      });
    }
  });
  themeRow.control.append(themeSelect);
  card.append(themeRow.row);

  // 9. Night Dim
  card.append(
    createBooleanSettingRow(
      "夜间柔光护眼模式",
      "晚间 22:00 - 次日 06:00 自动微降亮度，陪伴不刺眼。",
      state.prefs.night_dim_enabled,
      state.settingsSaving,
      ctx.isDisposed,
      (checked) => void ctx.controller.saveLocalPrefs({ night_dim_enabled: checked }),
    ),
  );

  ctx.main.append(card);
}
