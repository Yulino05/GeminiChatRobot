"""跨平台路径策略、日志/备份路径构造与纯只读权限元数据探测。

职责与边界：
- 仅依赖 Python 标准库，不导入 `integrations/*`、`adapters/*` 或 `tools/*`；
- 统一通过 `pathlib.Path`、`PureWindowsPath` / `PurePosixPath`、`resolve(strict=False)` 与
  `os.path` 处理路径，禁止手动拼接平台专属分隔符；
- 保留 Windows 驱动器、UNC 路径与 Linux/POSIX 绝对路径语义，并提供不依赖宿主操作系统的
  纯路径推导函数供全平台单测校验；
- `inspect_path_readonly()` 仅调用 `os.access` 与只读元数据检查，严禁创建临时文件或目录。
"""

from __future__ import annotations

import ntpath
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path, PurePosixPath, PureWindowsPath

DEFAULT_BACKUP_DIR_NAME: str = "backups"
DEFAULT_DB_STEM: str = "memory"

_SAFE_STEM_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_SAFE_TIMESTAMP_RE = re.compile(r"^[A-Za-z0-9_T-]+$")


class PathStyle(StrEnum):
    """跨平台纯路径形态分类。"""

    WINDOWS_DRIVE = "windows_drive"
    WINDOWS_UNC = "windows_unc"
    POSIX = "posix"
    RELATIVE = "relative"


@dataclass(frozen=True)
class LogFilePaths:
    """主程序按天轮转日志文件路径集合。"""

    logs_dir: Path
    bot_log: Path
    error_log: Path
    http_log: Path


@dataclass(frozen=True)
class PathReadonlySnapshot:
    """目标路径的纯只读元数据与 `os.access` 权限快照（不含原始绝对路径文本）。"""

    exists: bool
    is_dir: bool
    is_file: bool
    is_absolute: bool
    readable: bool
    writable: bool
    parent_exists: bool
    parent_writable: bool
    nearest_existing_writable: bool


def _coerce_raw_text(raw: str | os.PathLike[str]) -> str:
    text = os.fspath(raw).strip()
    if not text:
        raise ValueError("路径不能为空")
    return text


def classify_pure_path(raw: str | os.PathLike[str]) -> PathStyle:
    """在任意宿主操作系统上判定路径属于 Windows 驱动器、UNC、POSIX 绝对路径或相对路径。"""
    text = _coerce_raw_text(raw)
    if text.startswith("\\\\"):
        drive, _ = ntpath.splitdrive(text)
        if drive.startswith("\\\\"):
            return PathStyle.WINDOWS_UNC
    if len(text) >= 2 and text[0].isalpha() and text[1] == ":":
        return PathStyle.WINDOWS_DRIVE
    if text.startswith("/"):
        return PathStyle.POSIX
    return PathStyle.RELATIVE


def parse_pure_path(raw: str | os.PathLike[str]) -> PureWindowsPath | PurePosixPath:
    """按原始路径风格构造 `PureWindowsPath` 或 `PurePosixPath`，保留跨平台语义。"""
    text = _coerce_raw_text(raw)
    style = classify_pure_path(text)
    if style in {PathStyle.WINDOWS_DRIVE, PathStyle.WINDOWS_UNC}:
        return PureWindowsPath(text)
    if style is PathStyle.POSIX:
        return PurePosixPath(text)
    if "\\" in text and "/" not in text:
        return PureWindowsPath(text)
    return PurePosixPath(text)


def is_cross_platform_absolute(raw: str | os.PathLike[str]) -> bool:
    """判断路径是否为合法的 Windows 驱动器绝对路径、UNC 路径或 POSIX 绝对路径。"""
    text = _coerce_raw_text(raw)
    style = classify_pure_path(text)
    if style is PathStyle.WINDOWS_UNC:
        return PureWindowsPath(text).is_absolute()
    if style is PathStyle.WINDOWS_DRIVE:
        return PureWindowsPath(text).is_absolute()
    if style is PathStyle.POSIX:
        return PurePosixPath(text).is_absolute()
    return False


def join_pure_path(
    base: str | os.PathLike[str],
    *parts: str,
) -> PureWindowsPath | PurePosixPath:
    """在保留基路径平台风格的前提下拼接子路径段，禁止手动拼接分隔符。"""
    current = parse_pure_path(base)
    for part in parts:
        cleaned = str(part).strip()
        if not cleaned:
            raise ValueError("拼接子路径段不能为空")
        current = current / cleaned
    return current


def _sanitize_db_stem(db_stem: str) -> str:
    cleaned = str(db_stem or "").strip()
    if not cleaned:
        return DEFAULT_DB_STEM
    if "/" in cleaned or "\\" in cleaned or ".." in cleaned or not _SAFE_STEM_RE.fullmatch(cleaned):
        raise ValueError(f"非法的数据库文件名前缀: {db_stem!r}")
    return cleaned


def _format_migration_backup_filename(
    db_stem: str,
    from_version: int,
    to_version: int,
    *,
    timestamp: str,
    seq: int = 0,
) -> str:
    stem = _sanitize_db_stem(db_stem)
    if isinstance(from_version, bool) or not isinstance(from_version, int) or from_version < 0:
        raise ValueError(f"非法的起始 schema 版本: {from_version!r}")
    if isinstance(to_version, bool) or not isinstance(to_version, int) or to_version <= 0:
        raise ValueError(f"非法的目标 schema 版本: {to_version!r}")
    if isinstance(seq, bool) or not isinstance(seq, int) or seq < 0:
        raise ValueError(f"非法的备份序号: {seq!r}")
    ts = str(timestamp or "").strip()
    if not ts or not _SAFE_TIMESTAMP_RE.fullmatch(ts):
        raise ValueError(f"非法的备份时间戳标记: {timestamp!r}")
    if seq > 0:
        return f"{stem}_{ts}_{seq:02d}_from_v{from_version}_to_v{to_version}.db"
    return f"{stem}_{ts}_from_v{from_version}_to_v{to_version}.db"


def format_backup_timestamp(dt: datetime | None = None) -> str:
    """生成 UTC 迁移备份文件名时间戳（`YYYYMMDDTHHMMSS_ffffffZ`）。"""
    target = dt.astimezone(UTC) if dt is not None else datetime.now(UTC)
    return target.strftime("%Y%m%dT%H%M%S_%fZ")


def derive_pure_backup_location(
    db_path: str | os.PathLike[str],
    backup_dir: str | os.PathLike[str] | None = None,
) -> tuple[PureWindowsPath | PurePosixPath, str]:
    """跨平台纯路径推导迁移备份目录与数据库 stem（支持 Windows 驱动器、UNC 与 Linux）。"""
    pure_db = parse_pure_path(db_path)
    db_stem = _sanitize_db_stem(pure_db.stem or DEFAULT_DB_STEM)
    if backup_dir is not None and str(backup_dir).strip():
        return parse_pure_path(backup_dir), db_stem
    return pure_db.parent / DEFAULT_BACKUP_DIR_NAME, db_stem


def build_pure_migration_backup_path(
    backup_dir: PureWindowsPath | PurePosixPath | str,
    db_stem: str,
    from_version: int,
    to_version: int,
    *,
    timestamp: str,
    seq: int = 0,
) -> PureWindowsPath | PurePosixPath:
    """跨平台纯路径构造迁移备份文件完整路径，不依赖宿主操作系统。"""
    base = (
        backup_dir
        if isinstance(backup_dir, (PureWindowsPath, PurePosixPath))
        else parse_pure_path(backup_dir)
    )
    filename = _format_migration_backup_filename(
        db_stem,
        from_version,
        to_version,
        timestamp=timestamp,
        seq=seq,
    )
    return base / filename


def normalize_path(raw: Path | str, *, base_dir: Path | None = None) -> Path:
    """将输入路径通过 `Path` 与 `resolve(strict=False)` 归一化，不访问或创建磁盘文件。"""
    text = _coerce_raw_text(raw)
    candidate = Path(text)
    if not candidate.is_absolute() and base_dir is not None:
        candidate = Path(base_dir) / candidate
    return candidate.resolve(strict=False)


def resolve_log_file_paths(
    logs_dir: Path | str,
    *,
    base_dir: Path | None = None,
) -> LogFilePaths:
    """解析标准化日志目录及 `bot.log` / `error.log` / `http.log` 路径。"""
    resolved_dir = normalize_path(logs_dir, base_dir=base_dir)
    return LogFilePaths(
        logs_dir=resolved_dir,
        bot_log=resolved_dir / "bot.log",
        error_log=resolved_dir / "error.log",
        http_log=resolved_dir / "http.log",
    )


def resolve_backup_dir(
    db_path: Path | str,
    backup_dir: Path | str | None = None,
    *,
    base_dir: Path | None = None,
) -> tuple[Path, str]:
    """从主库路径派生迁移备份目录与 `db_stem`（默认 `<db_parent>/backups`）。"""
    resolved_db = normalize_path(db_path, base_dir=base_dir)
    db_stem = _sanitize_db_stem(resolved_db.stem or DEFAULT_DB_STEM)
    if backup_dir is not None and str(backup_dir).strip():
        return normalize_path(backup_dir, base_dir=base_dir), db_stem
    return resolved_db.parent / DEFAULT_BACKUP_DIR_NAME, db_stem


def build_migration_backup_path(
    backup_dir: Path | str,
    db_stem: str,
    from_version: int,
    to_version: int,
    *,
    timestamp: str | None = None,
    seq: int = 0,
    base_dir: Path | None = None,
) -> Path:
    """构造单次 SQLite 迁移前在线备份文件的目标 `Path`（不创建目录或文件）。"""
    resolved_dir = normalize_path(backup_dir, base_dir=base_dir)
    ts = timestamp if timestamp is not None else format_backup_timestamp()
    filename = _format_migration_backup_filename(
        db_stem,
        from_version,
        to_version,
        timestamp=ts,
        seq=seq,
    )
    return resolved_dir / filename


def inspect_path_readonly(path: Path | str) -> PathReadonlySnapshot:
    """仅通过 `os.access` 与元数据只读检查路径状态，绝不创建任何临时文件或目录。"""
    target = Path(path)
    is_abs = target.is_absolute() or is_cross_platform_absolute(target)
    exists = target.exists()
    is_dir = target.is_dir() if exists else False
    is_file = target.is_file() if exists else False
    readable = bool(exists and os.access(target, os.R_OK))
    writable = bool(exists and os.access(target, os.W_OK))

    parent = target.parent
    parent_exists = parent.exists() and parent.is_dir()
    parent_writable = bool(parent_exists and os.access(parent, os.W_OK))

    nearest_writable = writable if exists else parent_writable
    if not exists and not parent_exists:
        probe = parent
        while True:
            if probe.exists():
                nearest_writable = bool(probe.is_dir() and os.access(probe, os.W_OK))
                break
            next_parent = probe.parent
            if next_parent == probe:
                nearest_writable = False
                break
            probe = next_parent

    return PathReadonlySnapshot(
        exists=exists,
        is_dir=is_dir,
        is_file=is_file,
        is_absolute=is_abs,
        readable=readable,
        writable=writable,
        parent_exists=parent_exists,
        parent_writable=parent_writable,
        nearest_existing_writable=nearest_writable,
    )
