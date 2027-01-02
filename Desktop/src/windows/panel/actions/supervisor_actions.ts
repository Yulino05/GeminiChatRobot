import {
  SupervisorClient,
  buildSafeConfigPatch,
  classifySupervisorError,
  redactSupervisorErrorText,
} from "../../../bridge/supervisor_client";
import {
  buildInitialDraft,
  type PanelActionContext,
  type PanelState,
} from "../panel_types";

export async function refreshConfigAndStatusAction(
  ctx: PanelActionContext,
): Promise<void> {
  if (ctx.isDisposed()) {
    return;
  }
  const gen = ctx.getOpGen();
  ctx.patchState({ configLoading: true });

  try {
    const [statusRes, configRes] = await Promise.all([
      ctx.supervisor.getStatus(),
      ctx.supervisor.getConfig(),
    ]);

    if (ctx.isDisposed() || gen !== ctx.getOpGen()) {
      return;
    }

    const nextPatch: Partial<PanelState> = {
      configLoading: false,
    };

    if (statusRes.ok) {
      nextPatch.supervisorStatus = statusRes.data;
      nextPatch.supervisorError = null;
      nextPatch.configNeedsRestartHint = Boolean(statusRes.data.pending_restart);
    } else {
      nextPatch.supervisorStatus = null;
      nextPatch.supervisorError = statusRes.error;
    }

    if (configRes.ok) {
      nextPatch.configSchema = configRes.data.schema;
      nextPatch.configValues = configRes.data.values;
      nextPatch.configDraft = buildInitialDraft(
        configRes.data.schema,
        configRes.data.values,
      );
      nextPatch.configFieldErrors = {};
    } else if (!statusRes.ok) {
      nextPatch.supervisorError = statusRes.error;
    } else {
      nextPatch.configBanner = {
        tone: "error",
        text: `${configRes.error.title}：${configRes.error.detail}`,
      };
    }

    ctx.patchState(nextPatch);
  } catch (err) {
    if (ctx.isDisposed() || gen !== ctx.getOpGen()) {
      return;
    }
    const message = redactSupervisorErrorText(
      err instanceof Error ? err.message : String(err),
    );
    const classified = classifySupervisorError({
      ok: false,
      error: "supervisor_error",
      message,
    });
    ctx.patchState({
      configLoading: false,
      supervisorStatus: null,
      supervisorError: classified,
    });
  }
}

export async function refreshSupervisorStatusAction(
  ctx: PanelActionContext,
): Promise<void> {
  if (ctx.isDisposed()) {
    return;
  }
  const gen = ctx.getOpGen();
  try {
    const res = await ctx.supervisor.getStatus();
    if (ctx.isDisposed() || gen !== ctx.getOpGen()) {
      return;
    }
    if (res.ok) {
      ctx.patchState({
        supervisorStatus: res.data,
        supervisorError: null,
        configNeedsRestartHint: Boolean(res.data.pending_restart),
      });
    } else {
      ctx.patchState({
        supervisorStatus: null,
        supervisorError: res.error,
      });
    }
  } catch (err) {
    if (ctx.isDisposed() || gen !== ctx.getOpGen()) {
      return;
    }
    const message = redactSupervisorErrorText(
      err instanceof Error ? err.message : String(err),
    );
    ctx.patchState({
      supervisorStatus: null,
      supervisorError: classifySupervisorError({
        ok: false,
        error: "supervisor_error",
        message,
      }),
    });
  }
}

export function setConfigDraftValueAction(
  ctx: PanelActionContext,
  key: string,
  value: string,
): void {
  if (ctx.isDisposed()) {
    return;
  }
  const state = ctx.getState();
  const nextErrors = { ...state.configFieldErrors };
  delete nextErrors[key];
  ctx.patchState({
    configDraft: {
      ...state.configDraft,
      [key]: value,
    },
    configFieldErrors: nextErrors,
  });
}

export function resetConfigDraftAction(ctx: PanelActionContext): void {
  if (ctx.isDisposed()) {
    return;
  }
  const state = ctx.getState();
  ctx.patchState({
    configDraft: buildInitialDraft(state.configSchema, state.configValues),
    configFieldErrors: {},
    configBanner: null,
  });
}

export async function saveConfigAction(
  ctx: PanelActionContext,
): Promise<boolean> {
  const state = ctx.getState();
  if (ctx.isDisposed() || state.configSaving) {
    return false;
  }
  const gen = ctx.getOpGen();

  const built = buildSafeConfigPatch(
    state.configSchema,
    state.configValues,
    state.configDraft,
  );
  if (!built.ok) {
    ctx.patchState({
      configFieldErrors: built.errors,
      configBanner: {
        tone: "error",
        text: "部分配置项未通过白名单校验，请先修正标红字段。",
      },
    });
    return false;
  }

  const patchKeys = Object.keys(built.patch);
  if (patchKeys.length === 0) {
    ctx.patchState({
      configFieldErrors: {},
      configBanner: {
        tone: "info",
        text: "未检测到变更项（敏感字段留空或保持掩码不会覆盖原值）。",
      },
    });
    return false;
  }

  const sensitiveKeySet = new Set<string>();
  for (const spec of state.configSchema) {
    if (spec.sensitive || state.configValues[spec.key]?.is_sensitive === true) {
      sensitiveKeySet.add(spec.key);
    }
  }
  const sensitiveValues = patchKeys
    .filter((key) => sensitiveKeySet.has(key))
    .map((key) => built.patch[key]);

  ctx.patchState({
    configSaving: true,
    configFieldErrors: {},
    configBanner: null,
  });

  let res: Awaited<ReturnType<SupervisorClient["updateConfig"]>>;
  try {
    res = await ctx.supervisor.updateConfig(built.patch, sensitiveValues);
  } catch (err) {
    if (ctx.isDisposed() || gen !== ctx.getOpGen()) {
      return false;
    }
    const message = redactSupervisorErrorText(
      err instanceof Error ? err.message : String(err),
      sensitiveValues,
    );
    const classified = classifySupervisorError(
      { ok: false, error: "supervisor_error", message },
      null,
      sensitiveValues,
    );
    ctx.patchState({
      configSaving: false,
      configBanner: {
        tone: "error",
        text: `${classified.title}：${classified.detail}`,
      },
    });
    return false;
  }

  if (ctx.isDisposed() || gen !== ctx.getOpGen()) {
    return false;
  }

  if (!res.ok) {
    ctx.patchState({
      configSaving: false,
      configBanner: {
        tone: "error",
        text: `${res.error.title}：${res.error.detail}`,
      },
    });
    return false;
  }

  const updatedCount = res.data.updated_keys.length || patchKeys.length;
  const needsRestart = Boolean(
    res.data.restart_required ||
      res.data.pending_restart ||
      built.restartRequired,
  );

  ctx.patchState({
    configSaving: false,
    configNeedsRestartHint: needsRestart,
    configBanner: {
      tone: needsRestart ? "warn" : "success",
      text: needsRestart
        ? `已保存 ${updatedCount} 项配置（Supervisor 已在写入前自动备份原配置文件）。部分项需重启核心进程后生效。`
        : `已保存 ${updatedCount} 项配置（Supervisor 已在写入前自动备份原配置文件），已即时生效。`,
    },
  });

  await refreshConfigAndStatusAction(ctx);
  if (!ctx.isDisposed() && gen === ctx.getOpGen() && needsRestart) {
    ctx.patchState({ configNeedsRestartHint: true });
  }
  return true;
}

export async function runProcessAction(
  ctx: PanelActionContext,
  action: "start" | "stop" | "restart" | "recover",
  invoker: () => ReturnType<SupervisorClient["startCore"]>,
): Promise<boolean> {
  if (ctx.isDisposed() || ctx.getState().supervisorBusy) {
    return false;
  }
  const gen = ctx.getOpGen();
  ctx.patchState({
    supervisorBusy: true,
    supervisorBanner: null,
  });

  let res: Awaited<ReturnType<SupervisorClient["startCore"]>>;
  try {
    res = await invoker();
  } catch (err) {
    if (ctx.isDisposed() || gen !== ctx.getOpGen()) {
      return false;
    }
    const message = redactSupervisorErrorText(
      err instanceof Error ? err.message : String(err),
    );
    const classified = classifySupervisorError({
      ok: false,
      error: "supervisor_error",
      message,
    });
    ctx.patchState({
      supervisorBusy: false,
      supervisorError: classified,
      supervisorBanner: {
        tone: "error",
        text: `${classified.title}：${classified.detail}`,
      },
    });
    return false;
  }

  if (ctx.isDisposed() || gen !== ctx.getOpGen()) {
    return false;
  }

  if (!res.ok) {
    ctx.patchState({
      supervisorBusy: false,
      supervisorError: res.error,
      supervisorBanner: {
        tone: "error",
        text: `${res.error.title}：${res.error.detail}`,
      },
    });
    return false;
  }

  const labelByAction: Record<typeof action, string> = {
    start: "已发送启动指令",
    stop: "已停止核心进程",
    restart: "核心进程已完成重启",
    recover: "已完成人工确认并恢复启动核心进程",
  };

  ctx.patchState({
    supervisorBusy: false,
    supervisorStatus: res.data,
    supervisorError: null,
    configNeedsRestartHint: Boolean(res.data.pending_restart),
    supervisorBanner: {
      tone: "success",
      text: `${labelByAction[action]}（当前状态：${res.data.state}）。`,
    },
  });

  if (action !== "stop") {
    void ctx.syncStore.requestResync("manual");
  }
  return true;
}

export async function refreshLogsAction(
  ctx: PanelActionContext,
): Promise<void> {
  if (ctx.isDisposed() || ctx.getState().logsLoading) {
    return;
  }
  const gen = ctx.getOpGen();
  ctx.patchState({ logsLoading: true });
  try {
    const res = await ctx.supervisor.getLogs();
    if (ctx.isDisposed() || gen !== ctx.getOpGen()) {
      return;
    }
    if (res.ok) {
      ctx.patchState({
        logs: res.data,
        logsLoading: false,
        logsError: null,
      });
    } else {
      ctx.patchState({
        logsLoading: false,
        logsError: res.error,
      });
    }
  } catch (err) {
    if (ctx.isDisposed() || gen !== ctx.getOpGen()) {
      return;
    }
    const message = redactSupervisorErrorText(
      err instanceof Error ? err.message : String(err),
    );
    ctx.patchState({
      logsLoading: false,
      logsError: classifySupervisorError({
        ok: false,
        error: "supervisor_error",
        message,
      }),
    });
  }
}

export async function refreshDoctorAction(
  ctx: PanelActionContext,
): Promise<void> {
  if (ctx.isDisposed()) {
    return;
  }
  const gen = ctx.getOpGen();
  ctx.patchState({ doctorLoading: true, doctorError: null });
  try {
    const summary = await ctx.ipc.bridgeGetDoctorSummary();
    if (ctx.isDisposed() || gen !== ctx.getOpGen()) {
      return;
    }
    ctx.patchState({
      doctorSummary: summary,
      doctorLoading: false,
      doctorError: null,
    });
  } catch (err) {
    if (ctx.isDisposed() || gen !== ctx.getOpGen()) {
      return;
    }
    ctx.patchState({
      doctorLoading: false,
      doctorError:
        err instanceof Error
          ? err.message
          : "暂时无法获取 Doctor 只读自检摘要，请检查桥接连接",
    });
  }
}
