"""MUAI（暮暮）主程序入口：组装核心大脑 (core.BotBrain) 与外设适配器 (adapters.*)。

以后新增 B站 / 微信 / Discord / Telegram 等平台时，只需在 `src/adapters/` 新增外设文件，
并在此处的 `adapters` 列表中追加实例即可，无需改动 `src/core/` 大脑代码。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import sys
import threading
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from typing import Any, Protocol, cast

from adapters import ChannelAdapter
from adapters.bilibili import BilibiliAdapter
from adapters.desktop.factory import build_desktop_adapter
from adapters.qq.factory import build_qq_adapter
from core.brain import BotBrain
from core.config import settings
from core.path_policy import resolve_log_file_paths
from core.wiring import default_action_registry_factory, default_skill_registry_factory
from integrations.bilibili.auth import BiliAuthManager
from integrations.bilibili.client import BilibiliClient

# 按天轮转日志保留的历史文件天数（主业务 / 告警异常 / 底层 HTTP）
_LOG_BACKUP_DAYS: int = 7
_ERROR_LOG_BACKUP_DAYS: int = 14
_HTTP_LOG_BACKUP_DAYS: int = 3
# 归入 logs/http.log 且在终端与 logs/bot.log 中过滤常规 INFO 刷屏的第三方底层日志前缀
_CONSOLE_QUIET_LOGGERS: tuple[str, ...] = ("httpx", "httpx2", "google_genai.models")
_MODEL_TAIL_RE = re.compile(
    r"(\((?:minimal|low|medium|high|xhigh)\s+\d+(?:\.\d+)?s(?:\s*·\s*思\d+)?\))$"
)


def _enable_windows_ansi() -> bool:
    """尝试启用 Windows 控制台 VT100/ANSI 转义序列支持；检测 NO_COLOR 与 TTY。"""
    if os.environ.get("NO_COLOR"):
        return False
    stream = sys.stderr
    if not (hasattr(stream, "isatty") and stream.isatty()):
        return False
    if os.name != "nt":
        return True
    try:
        import ctypes

        kernel32 = ctypes.__dict__["windll"].kernel32
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(
                handle, mode.value | 0x0004
            )  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
        err_handle = kernel32.GetStdHandle(-12)  # STD_ERROR_HANDLE
        if kernel32.GetConsoleMode(err_handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(err_handle, mode.value | 0x0004)
        return True
    except Exception:
        return False


def _is_http_noise_logger(name: str) -> bool:
    clean = name or ""
    for prefix in _CONSOLE_QUIET_LOGGERS:
        if clean == prefix or clean.startswith(prefix + "."):
            return True
    return False


class _TerminalNoiseFilter(logging.Filter):
    """作用于终端与主业务 bot.log：过滤 httpx / httpx2 / google_genai.models 的 INFO 及以下刷屏日志。"""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno <= logging.INFO and _is_http_noise_logger(record.name):
            return False
        return True


class _HttpOnlyFilter(logging.Filter):
    """仅作用于 logs/http.log：专收 httpx / httpx2 / google_genai.models 底层网络请求流水。"""

    def filter(self, record: logging.LogRecord) -> bool:
        return _is_http_noise_logger(record.name)


class _QQStartupAdapter(Protocol):
    """Public QQ lifecycle surface needed by the startup credential check."""

    @property
    def is_stopped(self) -> bool: ...

    async def wait_until_connected(self, timeout: float = 15.0) -> bool: ...


class _CompactConsoleFormatter(logging.Formatter):
    """精简彩色终端日志格式：仅显示 HH:MM:SS，去掉常规 INFO 标签，兼容 Windows ANSI 分色。"""

    _RESET = "\x1b[0m"
    _DIM = "\x1b[90m"
    _CYAN = "\x1b[36m"
    _YELLOW = "\x1b[33m"
    _RED_BOLD = "\x1b[1;31m"

    def __init__(self, *, use_color: bool = True) -> None:
        super().__init__(datefmt="%H:%M:%S")
        self.use_color = use_color

    @staticmethod
    def _short_name(name: str) -> str:
        if name == "jiqimao":
            return "main"
        if name.startswith("jiqimao.adapter."):
            return name[len("jiqimao.adapter.") :]
        if name.startswith("jiqimao."):
            return name[len("jiqimao.") :]
        if name.startswith("muai.bili."):
            return f"bili.{name[len('muai.bili.') :]}"
        if name.startswith("muai."):
            return name[len("muai.") :]
        return name

    def format(self, record: logging.LogRecord) -> str:
        ts = self.formatTime(record, self.datefmt)
        short = self._short_name(record.name)
        msg = record.getMessage()

        if record.exc_info:
            exc_text = self.formatException(record.exc_info)
            msg = f"{msg}\n{exc_text}" if msg else exc_text

        if not self.use_color:
            lvl = "" if record.levelno == logging.INFO else f"[{record.levelname}] "
            return f"{ts} {lvl}{short}: {msg}"

        ts_col = f"{self._DIM}{ts}{self._RESET}"
        name_col = f"{self._CYAN}{short}{self._RESET}"
        if record.levelno >= logging.ERROR:
            lvl_col = f"{self._RED_BOLD}[{record.levelname}]{self._RESET} "
            msg_col = f"{self._RED_BOLD}{msg}{self._RESET}"
        elif record.levelno >= logging.WARNING:
            lvl_col = f"{self._YELLOW}[WARN]{self._RESET} "
            msg_col = f"{self._YELLOW}{msg}{self._RESET}"
        elif record.levelno < logging.INFO:
            lvl_col = f"{self._DIM}[DEBUG]{self._RESET} "
            msg_col = f"{self._DIM}{msg}{self._RESET}"
        else:
            lvl_col = ""
            # 行末模型思考/耗时小尾巴使用暗灰配色
            msg_col = _MODEL_TAIL_RE.sub(f"{self._DIM}\\1{self._RESET}", msg)

        return f"{ts_col} {lvl_col}{name_col}: {msg_col}"


def _is_running_under_tests() -> bool:
    """检测是否处于离线单测环境，避免测试运行向正式 ChatRobot/logs/ 写入生产日志。"""
    if os.environ.get("MUAI_DISABLE_FILE_LOGS", "").strip().lower() in {"1", "true", "yes"}:
        return True
    return ("unittest" in sys.modules) or ("pytest" in sys.modules)


def _setup_logging(
    logs_dir: Path,
    *,
    enable_file_handlers: bool | None = None,
    target_logger: logging.Logger | None = None,
) -> logging.Logger:
    """配置精简彩色终端输出与按维度三分流的按天轮转文件日志（bot.log / error.log / http.log）。

    Args:
        logs_dir: 日志文件输出目录。
        enable_file_handlers: 是否挂载文件日志；默认在单测环境下自动关闭以隔离生产日志。
        target_logger: 可选目标 Logger（默认使用 root logger，单测可传入独立 Logger 隔离验证）。

    Returns:
        主程序专用 Logger 实例。
    """
    root_logger = target_logger if target_logger is not None else logging.getLogger()
    write_files = (
        (not _is_running_under_tests())
        if enable_file_handlers is None
        else bool(enable_file_handlers)
    )

    if not root_logger.handlers:
        file_fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
        noise_filter = _TerminalNoiseFilter()

        stream_handler = logging.StreamHandler()
        stream_handler.setFormatter(_CompactConsoleFormatter(use_color=_enable_windows_ansi()))
        stream_handler.addFilter(noise_filter)
        root_logger.addHandler(stream_handler)

        if write_files:
            try:
                log_paths = resolve_log_file_paths(logs_dir)
                log_paths.logs_dir.mkdir(parents=True, exist_ok=True)
                # 1. logs/bot.log（7 天）：主业务流水，过滤 httpx/genai 常规 INFO 刷屏
                bot_handler = TimedRotatingFileHandler(
                    filename=str(log_paths.bot_log),
                    when="midnight",
                    interval=1,
                    backupCount=_LOG_BACKUP_DAYS,
                    encoding="utf-8",
                )
                bot_handler.setFormatter(file_fmt)
                bot_handler.addFilter(noise_filter)
                root_logger.addHandler(bot_handler)

                # 2. logs/error.log（14 天）：全仓 WARNING 及以上告警与异常堆栈
                error_handler = TimedRotatingFileHandler(
                    filename=str(log_paths.error_log),
                    when="midnight",
                    interval=1,
                    backupCount=_ERROR_LOG_BACKUP_DAYS,
                    encoding="utf-8",
                )
                error_handler.setLevel(logging.WARNING)
                error_handler.setFormatter(file_fmt)
                root_logger.addHandler(error_handler)

                # 3. logs/http.log（3 天）：底层网络与 SDK 请求流水
                http_handler = TimedRotatingFileHandler(
                    filename=str(log_paths.http_log),
                    when="midnight",
                    interval=1,
                    backupCount=_HTTP_LOG_BACKUP_DAYS,
                    encoding="utf-8",
                )
                http_handler.setFormatter(file_fmt)
                http_handler.addFilter(_HttpOnlyFilter())
                root_logger.addHandler(http_handler)
            except OSError as exc:
                stream_handler.stream.write(f"初始化文件日志失败，将仅输出到控制台: {exc}\n")

        root_logger.setLevel(logging.INFO)
    return logging.getLogger("jiqimao")


logger = _setup_logging(settings.logs_dir)


class SingleInstanceLock:
    """进程单实例文件锁：严防误开两个机器人实例同时连接平台导致重复回复。"""

    def __init__(self, lock_path: Path, pid_path: Path) -> None:
        self.lock_path = lock_path
        self.pid_path = pid_path
        self._fp: Any = None

    def read_existing_pid(self) -> str:
        try:
            return self.pid_path.read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    def acquire(self) -> bool:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fp = open(self.lock_path, "a+b")
        try:
            fp.seek(0)
            if os.name == "nt":
                import msvcrt

                if fp.read(1) == b"":
                    fp.write(b"0")
                    fp.flush()
                fp.seek(0)
                msvcrt.__dict__["locking"](fp.fileno(), msvcrt.__dict__["LK_NBLCK"], 1)
            else:
                import fcntl

                fcntl.__dict__["flock"](
                    fp.fileno(), fcntl.__dict__["LOCK_EX"] | fcntl.__dict__["LOCK_NB"]
                )
        except OSError:
            fp.close()
            return False

        self._fp = fp
        try:
            self.pid_path.write_text(str(os.getpid()), encoding="utf-8")
        except OSError:
            pass
        return True

    def release(self) -> None:
        if self._fp is None:
            return
        try:
            self._fp.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.__dict__["locking"](self._fp.fileno(), msvcrt.__dict__["LK_UNLCK"], 1)
            else:
                import fcntl

                fcntl.__dict__["flock"](self._fp.fileno(), fcntl.__dict__["LOCK_UN"])
        except OSError:
            pass
        finally:
            try:
                self._fp.close()
            except OSError:
                pass
            self._fp = None
        try:
            if self.pid_path.is_file() and self.read_existing_pid() == str(os.getpid()):
                self.pid_path.unlink()
        except OSError:
            pass


async def _run_bili_startup_credential_check(
    napcat_adapter: _QQStartupAdapter,
    bili_adapter: BilibiliAdapter,
    *,
    timeout: float = 15.0,
) -> None:
    """等 NapCat 建立 WebSocket 连接后再执行开机 B 站凭证检查，避免主人私聊通知丢失。"""
    await napcat_adapter.wait_until_connected(timeout=timeout)
    if napcat_adapter.is_stopped:
        return
    await bili_adapter.refresh_credentials_if_needed()


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="MUAI 主程序")
    parser.add_argument(
        "--control-stdio",
        action="store_true",
        help="启用 Supervisor 专用 stdin 单向 JSON 停止通道",
    )
    return parser.parse_args(argv)


def _start_control_stdio(loop: asyncio.AbstractEventLoop, stop_event: asyncio.Event) -> None:
    """启动仅从 stdin 接收 shutdown 指令的守护线程，stdout/stderr 保持纯日志流。"""

    def read_commands() -> None:
        try:
            for raw_line in sys.stdin:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    payload = json.loads(line)
                except json.JSONDecodeError:
                    logger.warning("收到无效的 Supervisor 控制指令，已忽略")
                    continue
                if isinstance(payload, dict) and payload.get("op") == "shutdown":
                    loop.call_soon_threadsafe(stop_event.set)
                    return
        except (OSError, ValueError):
            return

    threading.Thread(target=read_commands, name="muai-control-stdio", daemon=True).start()


async def main(*, control_stdio: bool = False) -> None:
    lock = SingleInstanceLock(
        lock_path=settings.runtime_dir / "bot.lock",
        pid_path=settings.runtime_dir / "bot.pid",
    )
    if not lock.acquire():
        old_pid = lock.read_existing_pid()
        pid_hint = f" (PID={old_pid})" if old_pid else ""
        logger.error(
            "检测到已有另一个 %s 实例正在运行%s！为防止重复回复同一条消息，本次启动已自动退出。"
            "如需重启，请先在旧窗口按 Ctrl+C 安全退出后再重新启动。",
            settings.bot_name,
            pid_hint,
        )
        sys.exit(1)

    needs_bili_client = bool(settings.enable_bilibili_adapter or settings.enable_video_watcher)
    bili_auth = BiliAuthManager(settings.bili_credentials_path) if needs_bili_client else None
    bili_client = BilibiliClient(auth=bili_auth) if bili_auth is not None else None
    brain = BotBrain(
        settings,
        video_source_client=bili_client,
        skill_registry_factory=default_skill_registry_factory,
        action_registry_factory=default_action_registry_factory,
    )
    qq_adapter = build_qq_adapter(
        settings,
        brain,
        version_label_getter=brain.changelog.get_current_version_label,
        on_connection_change=brain.on_platform_connection_change,
    )
    napcat_adapter = cast(_QQStartupAdapter, qq_adapter)
    adapters: list[ChannelAdapter] = [
        qq_adapter,
    ]
    bili_adapter: BilibiliAdapter | None = None
    if settings.enable_bilibili_adapter:
        bili_adapter = BilibiliAdapter(
            settings,
            brain,
            auth=bili_auth,
            client=bili_client,
            video_reader=(brain.video_watcher.reader if brain.video_watcher is not None else None),
            runtime_state_repo=brain.memory.runtime_state,
            sleep_hours=lambda: brain.state_engine.knobs.sleep_hours,
            on_risk_alert=brain.notify_owners_text,
        )
        adapters.append(bili_adapter)
        logger.info(
            "已按配置挂载 B 站评论区外设（mode=%s, dry_run=%s）",
            settings.bili_comment_mode,
            settings.bili_dry_run,
        )
    if bool(getattr(settings, "enable_desktop_bridge", False)):
        desktop_adapter = build_desktop_adapter(
            brain,
            config=settings.desktop_bridge_config,
            runtime_dir=settings.runtime_dir,
            bot_name=settings.bot_name,
            turn_trace_recorder=brain.turn_trace_recorder,
        )
        adapters.append(desktop_adapter)
        logger.info(
            "已按配置挂载独立桌面陪伴回环桥接（host=%s, port=%d）",
            settings.desktop_bridge_host,
            settings.desktop_bridge_port,
        )
    try:
        await brain.start_background_services()
        run_tasks = [ad.run_forever() for ad in adapters]
        if bili_adapter is not None:
            run_tasks.append(_run_bili_startup_credential_check(napcat_adapter, bili_adapter))
        if not control_stdio:
            await asyncio.gather(*run_tasks)
        else:
            stop_event = asyncio.Event()
            _start_control_stdio(asyncio.get_running_loop(), stop_event)
            adapter_tasks = [asyncio.create_task(task) for task in run_tasks]
            stop_task = asyncio.create_task(stop_event.wait())
            done, _ = await asyncio.wait(
                [*adapter_tasks, stop_task],
                return_when=asyncio.FIRST_COMPLETED,
            )
            if stop_task in done:
                for task in adapter_tasks:
                    task.cancel()
                await asyncio.gather(*adapter_tasks, return_exceptions=True)
            else:
                await asyncio.gather(*done - {stop_task})
                stop_task.cancel()
    finally:
        try:
            # 先停止适配器事件接收与轮询，再关闭核心后台任务。
            await asyncio.gather(*(ad.close() for ad in adapters), return_exceptions=True)
        finally:
            try:
                await brain.shutdown()
            finally:
                lock.release()


if __name__ == "__main__":
    try:
        asyncio.run(main(control_stdio=_parse_args().control_stdio))
    except KeyboardInterrupt:
        pass
