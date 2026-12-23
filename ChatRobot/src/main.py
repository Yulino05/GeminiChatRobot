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
import sys
from typing import Any

from adapters import NapCatAdapter, PlatformAdapter
from core.brain import BotBrain
from core.config import settings


# 按天轮转日志保留的历史文件天数
_LOG_BACKUP_DAYS: int = 7


def _setup_logging(logs_dir: Path) -> logging.Logger:
    """配置控制台与按天轮转文件日志。

    Args:
        logs_dir: 日志文件输出目录。

    Returns:
        主程序专用 Logger 实例。
    """
    root_logger = logging.getLogger()
    if not root_logger.handlers:
        fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
        stream_handler = logging.StreamHandler()
        stream_handler.setFormatter(fmt)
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
            file_handler.setFormatter(fmt)
            root_logger.addHandler(file_handler)
        except OSError as exc:
            stream_handler.stream.write(f"初始化文件日志失败，将仅输出到控制台: {exc}\n")

        root_logger.setLevel(logging.INFO)
    return logging.getLogger("jiqimiao")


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
        lock_path=settings.db_path.parent / "bot.lock",
        pid_path=settings.db_path.parent / "bot.pid",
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
        # 未来拓展新外设只需在此追加，例如：
        # BilibiliAdapter(settings, brain),
    ]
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
