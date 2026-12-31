"""LLM 报错分类、密钥脱敏、独立错误日志归档与主人私聊告警上报器。

功能职责：
1. 自动识别并分类 Gemini API / 网络代理 / JSON 解析等常见报错原因，输出直观中文诊断；
2. 自动脱敏错误文本与堆栈中的 API Key，严防密钥写入日志或外发；
3. 将每次报错整理归档至 `logs/llm_errors.log`（带完整堆栈的可读排障日志）与
   `logs/llm_errors.jsonl`（单行结构化索引，便于后续统计与检索）；
4. 通过异步回调经 QQ 私聊向 `OWNER_QQ` 汇报报错原因，并内置同类报错冷却合并机制防止刷屏。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import time
import traceback
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from core.llm_providers.protocol import ProviderError
from core.llm_providers.router import RoutedProviderError

logger = logging.getLogger(__name__)

# 匹配 Google AI Studio 风格 API Key (`AIza...`)、OpenAI 风格密钥 (`sk-...`)、Bearer 与常见敏感键值
_GOOGLE_KEY_RE = re.compile(r"AIza[0-9A-Za-z_\-]{8,}")
_OPENAI_KEY_RE = re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}")
_QUERY_KEY_RE = re.compile(r"([?&](?:api_)?key=)([^&\s\"']+)", re.IGNORECASE)
_AUTH_HEADER_RE = re.compile(r"(authorization\s*:\s*bearer\s+)[^\s,;]+", re.IGNORECASE)
_BEARER_TOKEN_RE = re.compile(r"\b(Bearer\s+)[A-Za-z0-9._\-+/=]{6,}", re.IGNORECASE)
_SENSITIVE_KV_RE = re.compile(
    r"(?i)\b((?:api[_-]?key|access[_-]?token|refresh[_-]?token|cookie|set-cookie|"
    r"sessdata|bili_jct|authorization|secret|password)\s*[:=]\s*)[^\s,;\"']+"
)
# 私聊推送给主人的错误摘要最大截断字符数，保持手机端阅读清爽
_MAX_DM_SUMMARY_CHARS: int = 220
# 结构化 JSONL 中单条错误摘要的最大保存字符数
_MAX_LOG_SUMMARY_CHARS: int = 500


@dataclass
class LLMErrorEvent:
    """单次 LLM 调用失败的标准化诊断事件。"""

    error_id: str
    timestamp: str
    unix_ts: int
    operation: str
    model: str
    category: str
    advice: str
    error_type: str
    summary: str
    traceback_text: str
    session_id: str = ""
    suppressed_since_last: int = 0
    provider: str = ""
    capability: str = ""


def sanitize_error_text(
    text: str,
    api_key: str = "",
    *,
    extra_secrets: Sequence[str] = (),
) -> str:
    """抹除错误消息与堆栈中可能出现的明文 API Key、Bearer Token 与 Cookie。"""
    if not text:
        return ""
    cleaned = text
    for raw_secret in (api_key, *extra_secrets):
        secret = (raw_secret or "").strip()
        if secret and len(secret) >= 8 and secret != "your_gemini_api_key_here":
            cleaned = cleaned.replace(secret, "***REDACTED_KEY***")
    cleaned = _GOOGLE_KEY_RE.sub("AIza***REDACTED***", cleaned)
    cleaned = _OPENAI_KEY_RE.sub("sk-***REDACTED***", cleaned)
    cleaned = _QUERY_KEY_RE.sub(r"\1***REDACTED***", cleaned)
    cleaned = _AUTH_HEADER_RE.sub(r"\1***REDACTED***", cleaned)
    cleaned = _BEARER_TOKEN_RE.sub(r"\1***REDACTED***", cleaned)
    cleaned = _SENSITIVE_KV_RE.sub(r"\1***REDACTED***", cleaned)
    return cleaned


def classify_llm_error(exc: BaseException) -> tuple[str, str]:
    """根据异常类型与错误消息推断直观的中文报错分类与排查建议。

    Returns:
        (原因分类标题, 简短排查建议)
    """
    raw_msg = f"{type(exc).__name__}: {exc}"
    lower = raw_msg.lower()
    provider_category = str(getattr(exc, "category", "") or "").lower()

    if provider_category == "rate_limit":
        return ("模型通道触发限流 (HTTP 429)", "检查上游配额或适当调大调用冷却时间")
    if provider_category == "server_error":
        return ("模型服务端临时故障 (HTTP 5xx)", "稍后重试或检查上游服务状态")
    if provider_category == "timeout":
        return ("网络请求或代理连接超时", "检查本机网络与代理配置是否畅通")
    if provider_category == "network_error":
        return ("网络或代理连接失败", "检查代理软件、网络连接或兼容端点地址")
    if provider_category in {"auth_error", "permission_denied"}:
        return ("API Key 无效、过期或无权限 (HTTP 401/403)", "检查 .env 中的模型 API Key 权限配置")
    if provider_category == "invalid_request":
        return ("请求参数或多媒体输入无效 (HTTP 400)", "检查模型参数、图片格式或单次输入长度")
    if provider_category == "content_blocked":
        return ("内容触发上游安全策略拦截", "触发消息或图片可能包含敏感内容被接口拒答")
    if provider_category in {"invalid_json_response", "truncated_output"}:
        return (
            "模型返回的结构化 JSON 解析或截断失败",
            "偶发格式偏移或输出截断，下一轮通常会自动恢复",
        )
    if provider_category == "circuit_open":
        return ("模型通道熔断冷却中", "主备通道暂时不可用，冷却结束后将自动探针恢复")
    if provider_category in {
        "unsupported_capability",
        "embedding_dimension",
        "schema_validation",
        "invalid_chat_response",
        "invalid_embedding_response",
        "embedding_count",
        "tool_arguments_invalid",
    }:
        return ("模型通道能力或输出校验失败", "检查通道能力声明、输出 Schema 和向量维度配置")

    if "未配置 gemini_api_key" in lower:
        return ("未配置 GEMINI_API_KEY", "请在 ChatRobot/.env 中填写有效的 GEMINI_API_KEY")

    if any(
        tok in lower
        for tok in ("429", "resource_exhausted", "quota", "rate limit", "too many requests")
    ):
        return (
            "配额耗尽或请求触发限流 (HTTP 429)",
            "检查 Google AI Studio 免费/付费额度，或适当调大群冷却时间",
        )

    if any(
        tok in lower
        for tok in (
            "api_key_invalid",
            "api key not valid",
            "401",
            "403",
            "permission_denied",
            "unauthenticated",
        )
    ):
        return (
            "API Key 无效、过期或无权限 (HTTP 401/403)",
            "检查 .env 中的 GEMINI_API_KEY 是否正确或被禁用",
        )

    if any(tok in lower for tok in ("404", "not_found")) and "model" in lower:
        return (
            "请求的模型名称不存在或已下线 (HTTP 404)",
            "检查 .env 中 GEMINI_MODEL / GEMINI_SUMMARY_MODEL 拼写",
        )

    if any(tok in lower for tok in ("400", "invalid_argument")):
        return ("请求参数或多媒体输入无效 (HTTP 400)", "检查模型参数、图片格式或单次输入长度")

    if any(
        tok in lower
        for tok in (
            "500",
            "502",
            "503",
            "504",
            "unavailable",
            "internal error",
            "overloaded",
            "bad gateway",
        )
    ):
        return ("Gemini 服务端临时过载或故障 (HTTP 5xx)", "通常为上游波动，稍后会自动恢复")

    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)) or any(
        tok in lower for tok in ("timeout", "timed out", "readtimeout", "connecttimeout")
    ):
        return (
            "网络请求或代理连接超时",
            "检查本机网络与 .env 中的 HTTP_PROXY / HTTPS_PROXY 是否畅通",
        )

    if any(
        tok in lower
        for tok in (
            "connecterror",
            "connectionerror",
            "proxyerror",
            "ssl",
            "eof occurred",
            "network",
            "dns",
        )
    ):
        return ("网络或代理连接失败", "检查代理软件是否开启、端口是否与 .env 一致")

    if isinstance(exc, json.JSONDecodeError) or "jsondecodeerror" in lower:
        return ("模型返回的结构化 JSON 解析失败", "偶发格式偏移，下一轮提炼通常会自动恢复")

    if any(tok in lower for tok in ("safety", "blocked", "prohibited", "recitation")):
        return ("内容触发上游安全策略拦截", "触发消息或图片可能包含敏感内容被接口拒答")

    return (
        f"未分类模型调用异常 ({type(exc).__name__})",
        "请查看 logs/llm_errors.log 中的完整堆栈定位",
    )


class LLMErrorReporter:
    """负责将 LLM 异常归档到 `logs/` 并按冷却策略私聊通知主人。"""

    def __init__(
        self,
        *,
        logs_dir: Path | str,
        get_api_key: Callable[[], str] | None = None,
        get_extra_secrets: Callable[[], Sequence[str]] | None = None,
        is_notify_enabled: Callable[[], bool] | None = None,
        get_notify_cooldown: Callable[[], float] | None = None,
        notify_callback: Callable[[LLMErrorEvent], Awaitable[bool]] | None = None,
    ) -> None:
        self.logs_dir = Path(logs_dir)
        self._get_api_key = get_api_key or (lambda: "")
        self._get_extra_secrets = get_extra_secrets or (lambda: ())
        self._is_notify_enabled = is_notify_enabled or (lambda: True)
        self._get_notify_cooldown = get_notify_cooldown or (lambda: 60.0)
        self._notify_callback = notify_callback

        self._lock = threading.Lock()
        self._seq: int = 0
        self._total_errors: int = 0
        self._last_event: LLMErrorEvent | None = None
        # 按 (provider, capability, operation, category) 记录上次发送私聊告警的 monotonic 时间与期间折叠次数
        self._last_notify_ts: dict[tuple[str, str, str, str], float] = {}
        self._suppressed_counts: dict[tuple[str, str, str, str], int] = {}
        self._pending_tasks: set[asyncio.Task[Any]] = set()

    @property
    def error_log_path(self) -> Path:
        return self.logs_dir / "llm_errors.log"

    @property
    def error_jsonl_path(self) -> Path:
        return self.logs_dir / "llm_errors.jsonl"

    @property
    def total_errors(self) -> int:
        return self._total_errors

    @property
    def last_event(self) -> LLMErrorEvent | None:
        return self._last_event

    def set_notify_callback(
        self, callback: Callable[[LLMErrorEvent], Awaitable[bool]] | None
    ) -> None:
        self._notify_callback = callback

    def format_owner_dm(self, event: LLMErrorEvent, bot_name: str = "暮暮") -> str:
        """格式化发送给主人的 QQ 私聊告警文本。"""
        short_summary = event.summary.replace("\r", " ").replace("\n", " ").strip()
        if len(short_summary) > _MAX_DM_SUMMARY_CHARS:
            short_summary = short_summary[: _MAX_DM_SUMMARY_CHARS - 3] + "..."

        scene_line = (
            f"{event.operation}（会话 {event.session_id}）" if event.session_id else event.operation
        )
        lines = [
            f"⚠️【{bot_name} LLM 报错告警】",
            f"• 时间：{event.timestamp}",
            f"• 场景：{scene_line}",
            f"• 模型：{event.model or '未指定'}",
        ]
        if event.provider or event.capability:
            channel_bits = [bit for bit in (event.provider, event.capability) if bit]
            lines.append(f"• 通道：{' / '.join(channel_bits)}")
        lines.extend(
            [
                f"• 原因：{event.category}",
                f"• 详情：{short_summary}",
                f"• 建议：{event.advice}",
                f"• 编号：{event.error_id}（已归档至 logs/llm_errors.log）",
            ]
        )
        if event.suppressed_since_last > 0:
            lines.append(
                f"（注：冷却期内另有 {event.suppressed_since_last} 次同类报错已合并记入日志）"
            )
        return "\n".join(lines)

    def _write_log_files(self, event: LLMErrorEvent) -> None:
        try:
            self.logs_dir.mkdir(parents=True, exist_ok=True)
            scene_info = f" | session={event.session_id}" if event.session_id else ""
            provider_info = f" | provider={event.provider}" if event.provider else ""
            cap_info = f" | capability={event.capability}" if event.capability else ""
            block = (
                f"{'=' * 78}\n"
                f"[{event.timestamp}] [{event.error_id}] operation={event.operation} | model={event.model}{provider_info}{cap_info}{scene_info}\n"
                f"原因分类: {event.category}\n"
                f"排查建议: {event.advice}\n"
                f"异常摘要: {event.error_type}: {event.summary}\n"
                f"堆栈详情:\n{event.traceback_text.rstrip()}\n\n"
            )
            with self.error_log_path.open("a", encoding="utf-8") as fp:
                fp.write(block)

            record = {
                "error_id": event.error_id,
                "timestamp": event.timestamp,
                "unix_ts": event.unix_ts,
                "operation": event.operation,
                "session_id": event.session_id,
                "provider": event.provider,
                "capability": event.capability,
                "model": event.model,
                "category": event.category,
                "advice": event.advice,
                "error_type": event.error_type,
                "summary": event.summary,
            }
            with self.error_jsonl_path.open("a", encoding="utf-8") as jfp:
                jfp.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError as exc:
            logger.warning("写入 LLM 错误归档日志失败 (%s): %s", self.logs_dir, exc)

    @staticmethod
    def _resolve_provider_label(exc: BaseException, explicit_provider: str) -> str:
        cleaned = (explicit_provider or "").strip().lower()
        if cleaned:
            return cleaned
        if isinstance(exc, RoutedProviderError) and exc.attempts:
            names: list[str] = []
            for attempt in exc.attempts:
                name = str(attempt.provider or "").strip().lower()
                if name and name not in names:
                    names.append(name)
            if names:
                return "+".join(names)
        return str(getattr(exc, "provider", "") or "").strip().lower()

    @staticmethod
    def _resolve_capability_label(exc: BaseException, explicit_capability: str) -> str:
        cleaned = (explicit_capability or "").strip().lower()
        if cleaned:
            return cleaned
        return str(getattr(exc, "capability", "") or "").strip().lower()

    @staticmethod
    def _format_sanitized_summary(
        exc: BaseException,
        *,
        api_key: str,
        extra_secrets: Sequence[str],
    ) -> str:
        if isinstance(exc, RoutedProviderError) and len(exc.attempts) > 1:
            parts: list[str] = []
            for attempt in exc.attempts:
                label = attempt.provider or "unknown"
                if attempt.model:
                    label = f"{label}({attempt.model})"
                detail = attempt.safe_message or attempt.error_category or "failed"
                parts.append(f"{label}={attempt.error_category or 'error'}:{detail}")
            merged = "主备通道均失败: " + "; ".join(parts)
            return sanitize_error_text(merged, api_key=api_key, extra_secrets=extra_secrets).strip()
        if isinstance(exc, ProviderError):
            return sanitize_error_text(
                exc.safe_message or exc.category or type(exc).__name__,
                api_key=api_key,
                extra_secrets=extra_secrets,
            ).strip()
        return sanitize_error_text(
            str(exc) or type(exc).__name__,
            api_key=api_key,
            extra_secrets=extra_secrets,
        ).strip()

    def report_error(
        self,
        *,
        operation: str,
        model: str,
        exc: BaseException,
        session_id: str = "",
        provider: str = "",
        capability: str = "",
        failover_succeeded: bool = False,
    ) -> LLMErrorEvent:
        """记录一次 LLM 报错并根据 `(provider, capability, operation, category)` 冷却策略异步触发主人私聊通知。

        当 `failover_succeeded=True` 时，仅归档本地日志，绝不向主人发送私聊告警。
        """
        now_dt = datetime.now()
        unix_ts = int(now_dt.timestamp())
        ts_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
        api_key = self._get_api_key()
        extra_secrets = tuple(self._get_extra_secrets() or ())

        resolved_provider = self._resolve_provider_label(exc, provider)
        resolved_capability = self._resolve_capability_label(exc, capability)
        category, advice = classify_llm_error(exc)
        raw_summary = self._format_sanitized_summary(
            exc,
            api_key=api_key,
            extra_secrets=extra_secrets,
        )
        if len(raw_summary) > _MAX_LOG_SUMMARY_CHARS:
            raw_summary = raw_summary[: _MAX_LOG_SUMMARY_CHARS - 3] + "..."

        if isinstance(exc, ProviderError):
            # 对已分类的 ProviderError 不展开底层原始上游异常正文，防敏感响应体落盘
            raw_tb = "".join(traceback.format_exception_only(type(exc), exc))
        else:
            raw_tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        clean_tb = sanitize_error_text(raw_tb, api_key=api_key, extra_secrets=extra_secrets)

        should_notify = False
        suppressed_prev = 0
        bucket = (resolved_provider, resolved_capability, operation, category)

        with self._lock:
            self._seq += 1
            self._total_errors += 1
            err_id = f"ERR-{now_dt.strftime('%Y%m%d-%H%M%S')}-{self._seq:03d}"

            if (
                not failover_succeeded
                and self._is_notify_enabled()
                and self._notify_callback is not None
            ):
                cooldown = max(0.0, float(self._get_notify_cooldown()))
                mono_now = time.monotonic()
                last_ts = self._last_notify_ts.get(bucket)
                if last_ts is None or (mono_now - last_ts) >= cooldown:
                    should_notify = True
                    suppressed_prev = self._suppressed_counts.pop(bucket, 0)
                    self._last_notify_ts[bucket] = mono_now
                else:
                    self._suppressed_counts[bucket] = self._suppressed_counts.get(bucket, 0) + 1

            event = LLMErrorEvent(
                error_id=err_id,
                timestamp=ts_str,
                unix_ts=unix_ts,
                operation=operation,
                model=model,
                category=category,
                advice=advice,
                error_type=type(exc).__name__,
                summary=raw_summary,
                traceback_text=clean_tb,
                session_id=session_id,
                suppressed_since_last=suppressed_prev,
                provider=resolved_provider,
                capability=resolved_capability,
            )
            self._last_event = event
            self._write_log_files(event)

        if should_notify and self._notify_callback is not None:
            try:
                loop = asyncio.get_running_loop()
                task = loop.create_task(self._dispatch_notify(event))
                self._pending_tasks.add(task)
                task.add_done_callback(self._pending_tasks.discard)
            except RuntimeError:
                # 当前无运行中的事件循环（如纯同步测试场景）则仅落盘日志
                pass

        return event

    async def _dispatch_notify(self, event: LLMErrorEvent) -> None:
        if self._notify_callback is None:
            return
        try:
            await self._notify_callback(event)
        except Exception as exc:
            logger.warning("向主人推送 LLM 报错私聊通知失败 (%s): %s", event.error_id, exc)

    async def flush_pending_notifications(self) -> None:
        """等待正在发送中的告警任务完成（供优雅关机与单元测试同步使用）。"""
        if self._pending_tasks:
            await asyncio.gather(*list(self._pending_tasks), return_exceptions=True)
