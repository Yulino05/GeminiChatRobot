import type { DesktopMemoryDecisionResponse } from "../../../types";
import {
  classifyMemoryIdempotentResult,
  type PanelActionContext,
} from "../panel_types";

export async function refreshMemoriesAction(
  ctx: PanelActionContext,
  limit = 20,
): Promise<void> {
  if (ctx.isDisposed()) {
    return;
  }
  const gen = ctx.getOpGen();
  ctx.patchState({ memoriesLoading: true, memoriesError: null });
  try {
    const res = await ctx.ipc.bridgeListPendingMemories(limit);
    if (ctx.isDisposed() || gen !== ctx.getOpGen()) {
      return;
    }
    ctx.patchState({
      memories: Array.isArray(res.items) ? res.items : [],
      memoriesLoading: false,
      memoriesError: null,
    });
  } catch (err) {
    if (ctx.isDisposed() || gen !== ctx.getOpGen()) {
      return;
    }
    ctx.patchState({
      memoriesLoading: false,
      memoriesError:
        err instanceof Error
          ? err.message
          : "无法读取待审批记忆列表，请检查核心桥接连接",
    });
  }
}

export async function decideMemoryAction(
  ctx: PanelActionContext,
  action: "approve" | "reject",
  candidateId: number,
): Promise<DesktopMemoryDecisionResponse | null> {
  if (ctx.isDisposed() || ctx.inFlightCandidateIds.has(candidateId)) {
    return null;
  }
  const gen = ctx.getOpGen();
  ctx.inFlightCandidateIds.add(candidateId);
  ctx.patchState({
    memoryInFlightIds: [...ctx.inFlightCandidateIds],
  });

  try {
    const res =
      action === "approve"
        ? await ctx.ipc.bridgeApproveMemory(candidateId)
        : await ctx.ipc.bridgeRejectMemory(candidateId);

    if (ctx.isDisposed() || gen !== ctx.getOpGen()) {
      return null;
    }

    const outcome = classifyMemoryIdempotentResult(
      action,
      candidateId,
      res.result ?? "",
      Boolean(res.ok),
    );
    const remaining = outcome.removeLocally
      ? ctx.getState().memories.filter((item) => item.candidate_id !== candidateId)
      : ctx.getState().memories;

    ctx.patchState({
      memories: remaining,
      memoryBanner: outcome.banner,
    });

    // Immediately refresh pending list and trigger bridge resync so pet corner glint updates.
    void ctx.syncStore.requestResync("manual");
    if (outcome.removeLocally) {
      void refreshMemoriesAction(ctx);
    }
    return res;
  } catch (err) {
    if (ctx.isDisposed() || gen !== ctx.getOpGen()) {
      return null;
    }
    const message = err instanceof Error ? err.message : String(err);
    const lower = message.toLowerCase();
    if (
      lower.includes("already_promoted") ||
      lower.includes("already_approved") ||
      lower.includes("already_rejected") ||
      lower.includes("expired")
    ) {
      const matchedCode = lower.includes("already_promoted")
        ? "already_promoted"
        : lower.includes("already_approved")
          ? "already_approved"
          : lower.includes("already_rejected")
            ? "already_rejected"
            : "expired";
      const outcome = classifyMemoryIdempotentResult(
        action,
        candidateId,
        matchedCode,
        false,
      );
      ctx.patchState({
        memories: ctx
          .getState()
          .memories.filter((item) => item.candidate_id !== candidateId),
        memoryBanner: outcome.banner,
      });
      void ctx.syncStore.requestResync("manual");
      void refreshMemoriesAction(ctx);
    } else {
      ctx.patchState({
        memoryBanner: {
          tone: "error",
          text: `候选 #${candidateId} 审批请求失败：${message}`,
        },
      });
    }
    return null;
  } finally {
    ctx.inFlightCandidateIds.delete(candidateId);
    if (!ctx.isDisposed() && gen === ctx.getOpGen()) {
      ctx.patchState({
        memoryInFlightIds: [...ctx.inFlightCandidateIds],
      });
    }
  }
}
