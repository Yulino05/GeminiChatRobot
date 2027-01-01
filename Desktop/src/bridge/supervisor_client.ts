import type { DesktopIpcClient } from "./tauri_ipc";
import type { SupervisorRpcResponse } from "../types";

export const SENSITIVE_MASK = "********" as const;

export type SupervisorState =
  | "STOPPED"
  | "STARTING"
  | "RUNNING"
  | "STOPPING"
  | "CRASHED"
  | "RESTART_BACKOFF"
  | "FAILED";

export interface SupervisorStatus {
  state: SupervisorState | string;
  pid: number | null;
  child_pid: number | null;
  started_at: number | null;
  pending_restart: boolean;
  crash_count: number;
}

export interface SupervisorLogItem {
  level: string;
  message: string;
}

export type SupervisorLogStreamFilter = "all" | "bot" | "error";

export type ConfigValueType = "url" | "string" | "enum" | "bool" | "int" | "float";

export interface SupervisorConfigSpec {
  key: string;
  value_type: ConfigValueType;
  default: string;
  sensitive: boolean;
  restart_required: boolean;
  allowed: string[];
  minimum: number | null;
  maximum: number | null;
}

export interface SensitiveConfigValueEntry {
  is_sensitive: true;
  has_value: boolean;
  masked: string;
  restart_required: boolean;
}

export interface PlainConfigValueEntry {
  is_sensitive: false;
  value: string;
  restart_required: boolean;
}

export type SupervisorConfigValueEntry =
  | SensitiveConfigValueEntry
  | PlainConfigValueEntry;

export interface SupervisorConfigSnapshot {
  schema: SupervisorConfigSpec[];
  values: Record<string, SupervisorConfigValueEntry>;
}

export interface SupervisorConfigUpdateResult {
  updated_keys: string[];
  backup_path?: string;
  restart_required: boolean;
  pending_restart: boolean;
}

export interface SupervisorHealthCheckResult {
  status: SupervisorStatus;
  config: string;
}

export type SupervisorDegradedKind =
  | "discovery_missing"
  | "discovery_stale"
  | "timeout"
  | "unauthorized"
  | "child_crashed"
  | "invalid_config"
  | "offline_mock"
  | "protocol_error"
  | "unknown";

export interface ClassifiedSupervisorError {
  kind: SupervisorDegradedKind;
  code: string;
  title: string;
  detail: string;
  recoverable: boolean;
}

export type SupervisorCallResult<T> =
  | { ok: true; data: T }
  | { ok: false; error: ClassifiedSupervisorError };

export interface ConfigPatchBuildResult {
  ok: boolean;
  patch: Record<string, string>;
  errors: Record<string, string>;
  skippedSensitiveKeys: string[];
  unknownKeys: string[];
  restartRequired: boolean;
}

const VALID_BOOL_TOKENS = new Set([
  "true",
  "false",
  "1",
  "0",
  "yes",
  "no",
  "on",
  "off",
]);

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function asNullableNumber(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

export function parseSupervisorStatus(raw: unknown): SupervisorStatus {
  const obj = isRecord(raw) ? raw : {};
  const state = typeof obj.state === "string" && obj.state.trim() ? obj.state.trim() : "STOPPED";
  return {
    state,
    pid: asNullableNumber(obj.pid),
    child_pid: asNullableNumber(obj.child_pid),
    started_at: asNullableNumber(obj.started_at),
    pending_restart: Boolean(obj.pending_restart),
    crash_count:
      typeof obj.crash_count === "number" && Number.isFinite(obj.crash_count)
        ? Math.max(0, Math.trunc(obj.crash_count))
        : 0,
  };
}

export function parseSupervisorLogs(raw: unknown): SupervisorLogItem[] {
  const obj = isRecord(raw) ? raw : {};
  const rawItems = Array.isArray(obj.items) ? obj.items : [];
  const items: SupervisorLogItem[] = [];
  for (const entry of rawItems) {
    if (!isRecord(entry)) {
      continue;
    }
    const level =
      typeof entry.level === "string" && entry.level.trim()
        ? entry.level.trim().toUpperCase()
        : "INFO";
    const message = typeof entry.message === "string" ? entry.message : "";
    items.push({ level, message });
  }
  return items;
}

export function parseSupervisorConfig(raw: unknown): SupervisorConfigSnapshot {
  const obj = isRecord(raw) ? raw : {};
  const rawSchema = Array.isArray(obj.schema) ? obj.schema : [];
  const schema: SupervisorConfigSpec[] = [];

  for (const item of rawSchema) {
    if (!isRecord(item) || typeof item.key !== "string" || !item.key.trim()) {
      continue;
    }
    const rawType = typeof item.value_type === "string" ? item.value_type : "string";
    const valueType: ConfigValueType =
      rawType === "url" ||
      rawType === "enum" ||
      rawType === "bool" ||
      rawType === "int" ||
      rawType === "float"
        ? rawType
        : "string";
    schema.push({
      key: item.key.trim(),
      value_type: valueType,
      default: typeof item.default === "string" ? item.default : String(item.default ?? ""),
      sensitive: Boolean(item.sensitive),
      restart_required: Boolean(item.restart_required),
      allowed: Array.isArray(item.allowed)
        ? item.allowed.filter((x): x is string => typeof x === "string")
        : [],
      minimum: asNullableNumber(item.minimum),
      maximum: asNullableNumber(item.maximum),
    });
  }

  const values: Record<string, SupervisorConfigValueEntry> = {};
  const rawValues = isRecord(obj.values) ? obj.values : {};
  for (const [key, entry] of Object.entries(rawValues)) {
    if (!isRecord(entry)) {
      continue;
    }
    if (entry.is_sensitive === true) {
      values[key] = {
        is_sensitive: true,
        has_value: Boolean(entry.has_value),
        masked: typeof entry.masked === "string" ? entry.masked : "",
        restart_required: Boolean(entry.restart_required),
      };
    } else {
      values[key] = {
        is_sensitive: false,
        value: typeof entry.value === "string" ? entry.value : String(entry.value ?? ""),
        restart_required: Boolean(entry.restart_required),
      };
    }
  }

  return { schema, values };
}

export function parseSupervisorConfigUpdate(raw: unknown): SupervisorConfigUpdateResult {
  const obj = isRecord(raw) ? raw : {};
  const listSource = Array.isArray(obj.updated_keys)
    ? obj.updated_keys
    : Array.isArray(obj.updated)
      ? obj.updated
      : [];
  const updatedKeys = listSource.filter((x): x is string => typeof x === "string");
  const backupPath =
    typeof obj.backup_path === "string" && obj.backup_path.trim()
      ? obj.backup_path.trim()
      : undefined;
  return {
    updated_keys: updatedKeys,
    backup_path: backupPath,
    restart_required: Boolean(obj.restart_required),
    pending_restart: Boolean(obj.pending_restart),
  };
}

function validateSpecValue(spec: SupervisorConfigSpec, cleaned: string): string | null {
  if (spec.value_type === "url") {
    if (!cleaned) {
      return `${spec.key} 不能为空`;
    }
    try {
      const parsed = new URL(cleaned);
      if ((parsed.protocol !== "ws:" && parsed.protocol !== "wss:") || !parsed.hostname) {
        return `${spec.key} 必须是包含有效主机名的 ws:// 或 wss:// 地址`;
      }
    } catch {
      return `${spec.key} 必须是包含有效主机名的 ws:// 或 wss:// 地址`;
    }
    return null;
  }

  if (spec.value_type === "enum") {
    if (!spec.allowed.includes(cleaned)) {
      return `${spec.key} 仅允许以下选项：${spec.allowed.join(" / ")}`;
    }
    return null;
  }

  if (spec.value_type === "bool") {
    if (!VALID_BOOL_TOKENS.has(cleaned.toLowerCase())) {
      return `${spec.key} 必须是有效布尔值（true / false）`;
    }
    return null;
  }

  if (spec.value_type === "int" || spec.value_type === "float") {
    if (!cleaned) {
      return `${spec.key} 不能为空`;
    }
    const num = Number(cleaned);
    if (!Number.isFinite(num)) {
      return `${spec.key} 必须是有效数字`;
    }
    if (spec.value_type === "int" && !Number.isInteger(num)) {
      return `${spec.key} 必须是整数`;
    }
    if (spec.minimum !== null && num < spec.minimum) {
      return `${spec.key} 不能小于 ${spec.minimum}`;
    }
    if (spec.maximum !== null && num > spec.maximum) {
      return `${spec.key} 不能大于 ${spec.maximum}`;
    }
    return null;
  }

  return null;
}

/**
 * Pure whitelist & anti-mask-writeback patch builder for Supervisor `config.update`.
 *
 * Guarantees:
 * - Unknown keys not present in `schema` are rejected and never submitted.
 * - Sensitive keys with empty/whitespace drafts OR the mask placeholder (`********`)
 *   are NEVER written back.
 * - Unchanged non-sensitive keys are omitted (minimal diff patch).
 * - Client-side schema type/range validation runs before any RPC call.
 */
export function buildSafeConfigPatch(
  schema: readonly SupervisorConfigSpec[],
  currentValues: Readonly<Record<string, SupervisorConfigValueEntry>>,
  draftInputs: Readonly<Record<string, string>>,
): ConfigPatchBuildResult {
  const specByKey = new Map<string, SupervisorConfigSpec>();
  for (const spec of schema) {
    specByKey.set(spec.key, spec);
  }

  const patch: Record<string, string> = {};
  const errors: Record<string, string> = {};
  const skippedSensitiveKeys: string[] = [];
  const unknownKeys: string[] = [];

  for (const key of Object.keys(draftInputs)) {
    if (!specByKey.has(key)) {
      unknownKeys.push(key);
      errors[key] = `未注册的白名单配置项：${key}`;
    }
  }

  for (const spec of schema) {
    if (!Object.prototype.hasOwnProperty.call(draftInputs, spec.key)) {
      continue;
    }

    const rawDraft = draftInputs[spec.key];
    const cleaned = String(rawDraft ?? "").replace(/[\r\n]/g, "").trim();
    const currentEntry = currentValues[spec.key];
    const isSensitive = spec.sensitive || currentEntry?.is_sensitive === true;

    if (isSensitive) {
      const entryMask =
        currentEntry && currentEntry.is_sensitive ? currentEntry.masked.trim() : "";
      if (
        cleaned.length === 0 ||
        cleaned === SENSITIVE_MASK ||
        (entryMask.length > 0 && cleaned === entryMask)
      ) {
        skippedSensitiveKeys.push(spec.key);
        continue;
      }
      const err = validateSpecValue(spec, cleaned);
      if (err) {
        errors[spec.key] = err;
        continue;
      }
      patch[spec.key] = cleaned;
      continue;
    }

    const err = validateSpecValue(spec, cleaned);
    if (err) {
      errors[spec.key] = err;
      continue;
    }

    const baseline =
      currentEntry && !currentEntry.is_sensitive
        ? String(currentEntry.value ?? "").trim()
        : spec.default.trim();

    if (cleaned !== baseline) {
      patch[spec.key] = cleaned;
    }
  }

  const restartRequired = Object.keys(patch).some((key) =>
    Boolean(specByKey.get(key)?.restart_required),
  );

  return {
    ok: Object.keys(errors).length === 0,
    patch,
    errors,
    skippedSensitiveKeys,
    unknownKeys,
    restartRequired,
  };
}

export function isErrorLogItem(item: SupervisorLogItem): boolean {
  const level = item.level.trim().toUpperCase();
  if (level === "ERROR" || level === "CRITICAL" || level === "FATAL") {
    return true;
  }
  const msg = item.message;
  if (!msg) {
    return false;
  }
  return (
    msg.includes("[ERROR]") ||
    msg.includes("[CRITICAL]") ||
    /traceback\s*\(most recent call last\)/i.test(msg) ||
    /\b(?:unhandled\s+exception|fatal\s+error)\b/i.test(msg)
  );
}

/**
 * Splits redacted Supervisor logs into `all` / `bot` (non-error) / `error` streams
 * with optional case-insensitive keyword matching.
 */
export function filterSupervisorLogs(
  items: readonly SupervisorLogItem[],
  streamFilter: SupervisorLogStreamFilter = "all",
  keyword = "",
): SupervisorLogItem[] {
  const needle = keyword.trim().toLowerCase();
  return items.filter((item) => {
    const isErr = isErrorLogItem(item);
    if (streamFilter === "error" && !isErr) {
      return false;
    }
    if (streamFilter === "bot" && isErr) {
      return false;
    }
    if (!needle) {
      return true;
    }
    return (
      item.message.toLowerCase().includes(needle) ||
      item.level.toLowerCase().includes(needle)
    );
  });
}

const REDACTED_TEXT = "<redacted>" as const;
const SENSITIVE_KEY_NAME_RE = /(?:token|key|secret|password|passwd|auth|cookie)/i;
const PREFIXED_API_KEY_RE = /\b(?:sk-[A-Za-z0-9._-]{6,}|AIza[A-Za-z0-9._-]{6,})\b/g;
const COOKIE_LINE_RE = /\b((?:set-)?cookie\s*:\s*)[^\r\n]+/gi;
const KV_SECRET_RE =
  /((?:["']?[A-Za-z0-9_]*(?:api_?key|access_?token|token|secret|password|passwd|auth|cookie)["']?)\s*[:=]\s*)(?:"[^"]*"|'[^']*'|[^\s,;'"`)\]}]+)/gi;

/**
 * Pure redactor ensuring submitted secrets, API keys, cookie headers, and key/token
 * assignments are never surfaced in UI error strings or logs.
 */
export function redactSupervisorErrorText(
  text: string,
  submittedSecrets: readonly string[] = [],
): string {
  let sanitized = String(text ?? "");
  if (!sanitized) {
    return "";
  }

  const uniqueSecrets = [...new Set(submittedSecrets.map((s) => s.trim()).filter(Boolean))]
    .sort((a, b) => b.length - a.length);
  for (const secret of uniqueSecrets) {
    if (secret !== SENSITIVE_MASK) {
      sanitized = sanitized.split(secret).join(REDACTED_TEXT);
    }
  }

  sanitized = sanitized.replace(PREFIXED_API_KEY_RE, REDACTED_TEXT);
  sanitized = sanitized.replace(COOKIE_LINE_RE, `$1${REDACTED_TEXT}`);
  sanitized = sanitized.replace(KV_SECRET_RE, `$1${REDACTED_TEXT}`);
  return sanitized;
}

export function classifySupervisorError(
  res: Pick<SupervisorRpcResponse, "ok" | "error" | "message">,
  status?: SupervisorStatus | null,
  submittedSecrets: readonly string[] = [],
): ClassifiedSupervisorError {
  const code = (res.error ?? "").trim().toLowerCase();
  const message = redactSupervisorErrorText(res.message ?? "", submittedSecrets).trim();

  if (code === "offline_mock") {
    return {
      kind: "offline_mock",
      code: "offline_mock",
      title: "离线预览模式",
      detail: message || "当前运行在独立前端预览环境，Supervisor 本地控制不可用。",
      recoverable: false,
    };
  }

  if (code === "discovery_missing" || code === "discovery_invalid") {
    return {
      kind: "discovery_missing",
      code,
      title: "Supervisor 尚未启动",
      detail:
        message ||
        "未检测到有效的本机 Supervisor 服务，请先启动 MUAI Supervisor 守护进程后再刷新。",
      recoverable: true,
    };
  }

  if (code === "timeout") {
    return {
      kind: "timeout",
      code: "timeout",
      title: "Supervisor 响应超时",
      detail: message || "本地控制进程暂时未响应，请稍后重试。",
      recoverable: true,
    };
  }

  if (code === "discovery_stale") {
    return {
      kind: "discovery_stale",
      code: "discovery_stale",
      title: "Supervisor 连接已断开",
      detail:
        message ||
        "本机守护进程可能已退出或端口已变更，请重新启动 Supervisor 后刷新。",
      recoverable: true,
    };
  }

  if (code === "unauthorized") {
    return {
      kind: "unauthorized",
      code: "unauthorized",
      title: "本地鉴权校验失败",
      detail:
        message ||
        "控制中心与本机 Supervisor 的会话令牌不匹配，请重启桌面端或刷新重试。",
      recoverable: true,
    };
  }

  if (code === "invalid_config") {
    return {
      kind: "invalid_config",
      code: "invalid_config",
      title: "配置项校验未通过",
      detail: message || "部分配置值不符合白名单规范，请检查输入后重试。",
      recoverable: true,
    };
  }

  if (
    code === "child_crashed" ||
    status?.state === "FAILED" ||
    /\bfailed\b/i.test(message)
  ) {
    return {
      kind: "child_crashed",
      code: code || "child_crashed",
      title: "核心进程已进入 FAILED 保护态",
      detail:
        message ||
        "核心进程连续异常退出已触发熔断保护，请排查脱敏日志后点击人工确认恢复启动。",
      recoverable: true,
    };
  }

  if (code === "protocol_error") {
    return {
      kind: "protocol_error",
      code: "protocol_error",
      title: "Supervisor 协议响应异常",
      detail: message || "收到无法解析的 Supervisor 响应内容。",
      recoverable: true,
    };
  }

  return {
    kind: "unknown",
    code: code || "supervisor_error",
    title: "Supervisor 操作未完成",
    detail: message || "调用本机 Supervisor 时发生未知错误。",
    recoverable: true,
  };
}

export class SupervisorClient {
  private readonly ipc: Pick<DesktopIpcClient, "supervisorRpc">;

  constructor(ipc: Pick<DesktopIpcClient, "supervisorRpc">) {
    this.ipc = ipc;
  }

  private async call<T>(
    method: string,
    params: Record<string, unknown>,
    parser: (raw: unknown) => T,
    sensitiveValues: readonly string[] = [],
  ): Promise<SupervisorCallResult<T>> {
    try {
      const res = await this.ipc.supervisorRpc(method, params);
      if (!res || !res.ok) {
        const sanitizedMessage = redactSupervisorErrorText(
          res?.message ?? "empty supervisor response",
          sensitiveValues,
        );
        const fallbackRes: SupervisorRpcResponse = {
          ok: false,
          error: res?.error ?? "protocol_error",
          message: sanitizedMessage,
        };
        return {
          ok: false,
          error: classifySupervisorError(fallbackRes, null, sensitiveValues),
        };
      }
      return {
        ok: true,
        data: parser(res.result),
      };
    } catch (err) {
      const rawMessage = err instanceof Error ? err.message : String(err);
      const sanitizedMessage = redactSupervisorErrorText(rawMessage, sensitiveValues);
      const synthetic: SupervisorRpcResponse = {
        ok: false,
        error: "discovery_stale",
        message: sanitizedMessage,
      };
      return {
        ok: false,
        error: classifySupervisorError(synthetic, null, sensitiveValues),
      };
    }
  }

  getStatus(): Promise<SupervisorCallResult<SupervisorStatus>> {
    return this.call("status", {}, parseSupervisorStatus);
  }

  startCore(): Promise<SupervisorCallResult<SupervisorStatus>> {
    return this.call("start", {}, parseSupervisorStatus);
  }

  stopCore(): Promise<SupervisorCallResult<SupervisorStatus>> {
    return this.call("stop", {}, parseSupervisorStatus);
  }

  restartCore(): Promise<SupervisorCallResult<SupervisorStatus>> {
    return this.call("restart", {}, parseSupervisorStatus);
  }

  /**
   * Manual recovery from `FAILED` state.
   * Uses `restart` because Supervisor `stop()` resets `FAILED -> STOPPED` before `start()`.
   */
  recoverFromFailed(): Promise<SupervisorCallResult<SupervisorStatus>> {
    return this.restartCore();
  }

  getLogs(): Promise<SupervisorCallResult<SupervisorLogItem[]>> {
    return this.call("logs", {}, parseSupervisorLogs);
  }

  getConfig(): Promise<SupervisorCallResult<SupervisorConfigSnapshot>> {
    return this.call("config.get", {}, parseSupervisorConfig);
  }

  updateConfig(
    values: Record<string, string>,
    sensitiveValues: readonly string[] = [],
  ): Promise<SupervisorCallResult<SupervisorConfigUpdateResult>> {
    const collectedSecrets: string[] = [...sensitiveValues];
    for (const [key, val] of Object.entries(values)) {
      const trimmed = String(val ?? "").trim();
      if (
        trimmed &&
        trimmed !== SENSITIVE_MASK &&
        SENSITIVE_KEY_NAME_RE.test(key)
      ) {
        collectedSecrets.push(trimmed);
      }
    }
    return this.call(
      "config.update",
      { values },
      parseSupervisorConfigUpdate,
      collectedSecrets,
    );
  }

  healthCheck(): Promise<SupervisorCallResult<SupervisorHealthCheckResult>> {
    return this.call("health_check", {}, (raw) => {
      const obj = isRecord(raw) ? raw : {};
      return {
        status: parseSupervisorStatus(obj.status),
        config: typeof obj.config === "string" ? obj.config : "unknown",
      };
    });
  }
}
