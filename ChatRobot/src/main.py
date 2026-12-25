"""及其猫主程序入口：组装核心大脑 (core.BotBrain) 与外设适配器 (adapters.*)。

以后新增 B站 / 微信 / Discord / Telegram 等平台时，只需在 `src/adapters/` 新增外设文件，
并在此处的 `adapters` 列表中追加实例即可，无需改动 `src/core/` 大脑代码。
"""

from __future__ import annotations

import asyncio
import logging
from logging.handlers import TimedRotatingFileHandler
import os
from pathlib import Path
import re
import sys
from typing import Any

from adapters import NapCatAdapter, PlatformAdapter
from adapters.bilibili import BilibiliAdapter
from core.brain import BotBrain
from core.config import settings


# 按天轮转日志保留的历史文件天数
_LOG_BACKUP_DAYS: int = 7
# 终端静默过滤的第三方高频 INFO 日志前缀（保留 WARNING 及以上，且不影响 logs/bot.log 完整落盘）
_CONSOLE_QUIET_LOGGERS: tuple[str, ...] = ("httpx", "httpx2", "google_genai.models")
_MODEL_TAIL_RE = re.compile(r"(\((?:minimal|low|medium|high|xhigh)\s+\d+(?:\.\d+)?s(?:\s*·\s*思\d+)?\))$")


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

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
        err_handle = kernel32.GetStdHandle(-12)  # STD_ERROR_HANDLE
        if kernel32.GetConsoleMode(err_handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(err_handle, mode.value | 0x0004)
        return True
    except Exception:
        return False


class _TerminalNoiseFilter(logging.Filter):
    """仅作用于终端 Handler：过滤 httpx / httpx2 / google_genai.models 的 INFO 及以下刷屏日志。"""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno <= logging.INFO:
            name = record.name or ""
            for prefix in _CONSOLE_QUIET_LOGGERS:
                if name == prefix or name.startswith(prefix + "."):
                    return False
        return True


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


def _setup_logging(logs_dir: Path) -> logging.Logger:
    """配置精简彩色终端输出与完整格式的按天轮转文件日志。

    Args:
        logs_dir: 日志文件输出目录。

    Returns:
        主程序专用 Logger 实例。
    """
    root_logger = logging.getLogger()
    if not root_logger.handlers:
        file_fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
        stream_handler = logging.StreamHandler()
        stream_handler.setFormatter(_CompactConsoleFormatter(use_color=_enable_windows_ansi()))
        stream_handler.addFilter(_TerminalNoiseFilter())
        root_logger.addHandler(stream_handler)

        try:
            logs_dir.mkdir(parents=True, exist_ok=True)
            file_handler = TimedRotatingFileHandler(
                filename=str(logs_dir / "bot.log"),
                when="midnight",
                interval=1,
                backupCount=_LOG_BACKUP_DAYS,
                encoding="utf-8",
            )
            file_handler.setFormatter(file_fmt)
            root_logger.addHandler(file_handler)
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
                msvcrt.locking(fp.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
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

                msvcrt.locking(self._fp.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._fp.fileno(), fcntl.LOCK_UN)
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


async def main() -> None:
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

    brain = BotBrain(settings)
    adapters: list[PlatformAdapter] = [
        NapCatAdapter(settings, brain),
    ]
    if settings.enable_bilibili_adapter:
        adapters.append(
            BilibiliAdapter(
                settings,
                brain,
                on_risk_alert=brain.notify_owners_text,
            )
        )
        logger.info(
            "已按配置挂载 B 站评论区外设（mode=%s, dry_run=%s）",
            settings.bili_comment_mode,
            settings.bili_dry_run,
        )
    try:
        await brain.start_background_services()
        await asyncio.gather(*(ad.run_forever() for ad in adapters))
    finally:
        try:
            await asyncio.gather(*(ad.close() for ad in adapters), return_exceptions=True)
            await brain.shutdown()
        finally:
            lock.release()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
