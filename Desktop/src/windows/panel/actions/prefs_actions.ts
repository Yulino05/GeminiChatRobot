import type { DesktopPrefs, EdgeDockSide } from "../../../types";
import { mergeAvailablePacks, type PanelActionContext } from "../panel_types";

export async function refreshAvailablePacksAction(
  ctx: PanelActionContext,
  packId?: string,
): Promise<void> {
  if (ctx.isDisposed()) {
    return;
  }
  const gen = ctx.getOpGen();
  try {
    const bundle = await ctx.ipc.assetReadPackManifest(packId);
    if (ctx.isDisposed() || gen !== ctx.getOpGen()) {
      return;
    }
    ctx.patchState({
      availablePacks: mergeAvailablePacks(
        bundle.available_packs,
        ctx.getState().prefs.pack_id,
      ),
    });
  } catch {
    if (ctx.isDisposed() || gen !== ctx.getOpGen()) {
      return;
    }
    const state = ctx.getState();
    ctx.patchState({
      availablePacks: mergeAvailablePacks(
        state.availablePacks,
        state.prefs.pack_id,
      ),
    });
  }
}

export async function saveLocalPrefsAction(
  ctx: PanelActionContext,
  patch: Partial<DesktopPrefs>,
): Promise<boolean> {
  if (ctx.isDisposed() || ctx.getState().settingsSaving) {
    return false;
  }
  const gen = ctx.getOpGen();
  ctx.patchState({
    settingsSaving: true,
    settingsBanner: null,
  });

  try {
    const updated = await ctx.ipc.prefsSave(patch);
    if (ctx.isDisposed() || gen !== ctx.getOpGen()) {
      return false;
    }
    ctx.patchState({
      prefs: updated,
      availablePacks: mergeAvailablePacks(
        ctx.getState().availablePacks,
        updated.pack_id,
      ),
      settingsSaving: false,
      settingsBanner: {
        tone: "success",
        text: "桌面端本地偏好已保存（仅写入本地 prefs.json，不影响后台运行配置）。",
      },
    });
    if (patch.pack_id !== undefined) {
      void refreshAvailablePacksAction(ctx, updated.pack_id);
    }
    return true;
  } catch (err) {
    if (ctx.isDisposed() || gen !== ctx.getOpGen()) {
      return false;
    }
    const message = err instanceof Error ? err.message : String(err);
    const isHotkeyError =
      patch.stealth_hotkey !== undefined || /hotkey|shortcut/i.test(message);
    ctx.patchState({
      settingsSaving: false,
      settingsBanner: {
        tone: "error",
        text: isHotkeyError
          ? `热键注册失败，已回滚并保留原热键（${ctx.getState().prefs.stealth_hotkey}）：${message}`
          : `保存本地偏好失败：${message}`,
      },
    });
    return false;
  }
}

export async function toggleEdgeDockAction(
  ctx: PanelActionContext,
  side?: EdgeDockSide,
): Promise<void> {
  if (ctx.isDisposed()) {
    return;
  }
  const gen = ctx.getOpGen();
  try {
    const res = await ctx.ipc.windowToggleEdgeDock(side);
    if (ctx.isDisposed() || gen !== ctx.getOpGen()) {
      return;
    }
    if (res) {
      ctx.patchState({
        prefs: {
          ...ctx.getState().prefs,
          docked: res.docked,
          dock_side: res.dock_side,
        },
        settingsBanner: {
          tone: "success",
          text: res.docked
            ? `已切换至屏幕${res.dock_side === "left" ? "左侧" : "右侧"}贴边探头模式。`
            : "已恢复桌面自由悬浮模式。",
        },
      });
    }
  } catch (err) {
    if (ctx.isDisposed() || gen !== ctx.getOpGen()) {
      return;
    }
    ctx.patchState({
      settingsBanner: {
        tone: "error",
        text:
          err instanceof Error
            ? `切换贴边状态失败：${err.message}`
            : "切换贴边状态失败",
      },
    });
  }
}
