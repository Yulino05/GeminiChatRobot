import type { PanelActionContext } from "../panel_types";

export async function refreshTurnTracesAction(
  ctx: PanelActionContext,
  limit = 50,
): Promise<void> {
  if (ctx.isDisposed()) {
    return;
  }
  const gen = ctx.getOpGen();
  ctx.patchState({ turnTracesLoading: true, turnTracesError: null });
  try {
    const res = await ctx.ipc.bridgeGetTurnTraces(limit);
    if (ctx.isDisposed() || gen !== ctx.getOpGen()) {
      return;
    }
    const enabled = Boolean(res?.enabled);
    const items = enabled && Array.isArray(res?.items) ? res.items : [];
    const currentSelected = ctx.getState().selectedTraceId;
    const stillExists =
      currentSelected !== null &&
      items.some((item) => item.trace_id === currentSelected);
    ctx.patchState({
      turnTracesEnabled: enabled,
      turnTraces: items,
      turnTracesLoading: false,
      turnTracesError: null,
      selectedTraceId: stillExists ? currentSelected : null,
    });
  } catch (err) {
    if (ctx.isDisposed() || gen !== ctx.getOpGen()) {
      return;
    }
    ctx.patchState({
      turnTracesLoading: false,
      turnTracesError:
        err instanceof Error
          ? err.message
          : "暂时无法获取单轮决策追踪，请检查桥接连接",
    });
  }
}

export function toggleSelectedTraceAction(
  ctx: PanelActionContext,
  traceId: string,
): void {
  if (ctx.isDisposed()) {
    return;
  }
  const cleaned = traceId.trim();
  if (!cleaned) {
    return;
  }
  const current = ctx.getState().selectedTraceId;
  ctx.patchState({
    selectedTraceId: current === cleaned ? null : cleaned,
  });
}
