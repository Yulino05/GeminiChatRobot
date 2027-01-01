"""MUAI 唯一只读自检诊断 CLI（默认 100% 离线只读、零写入、脱敏输出）。

命令行协议：
    python tools/doctor.py [--json] [--live] [--bvid BV...]
    python tools/doctor.py --live --probe-send --qq-target <target> --confirm-send

退出码契约：
    0 - 无 FAIL 项（允许 PASS / WARN / SKIPPED）
    1 - 至少存在一个 FAIL 项
    2 - 命令行参数错误
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import re
import shutil
import sqlite3
import sys
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import httpx  # noqa: E402

from adapters.bilibili.adapter import BilibiliAdapter  # noqa: E402
from adapters.qq.adapter import QQAdapter  # noqa: E402
from core.config import Settings  # noqa: E402
from core.doctor import (  # noqa: E402
    DoctorCheckResult,
    DoctorMode,
    DoctorReport,
    DoctorStatus,
)
from core.memory.migrations import (  # noqa: E402
    LATEST_SCHEMA_VERSION,
    MINIMUM_SUPPORTED_SCHEMA_VERSION,
)
from core.path_policy import (  # noqa: E402
    inspect_path_readonly,
    is_cross_platform_absolute,
    resolve_backup_dir,
)
from core.perception.manifest import (  # noqa: E402
    PLUGIN_EMBEDDING,
    PLUGIN_OCR,
    verify_plugin_manifest,
)
from core.protocol import PublishGate, SessionScope  # noqa: E402
from integrations.bilibili.auth import (  # noqa: E402
    DEFAULT_BILI_HEADERS,
    BiliAuthManager,
    BiliCredentials,
)
from integrations.bilibili.client import BilibiliClient  # noqa: E402
from integrations.common.readonly import (  # noqa: E402
    ReadOnlyAccessError,
    ReadOnlyRateLimitConfig,
    ReadOnlyRequestExecutor,
)
from integrations.napcat.gateway import NapCatTransport  # noqa: E402
from integrations.onebot_v11.client import OneBotClient  # noqa: E402

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

_BVID_RE = re.compile(r"^BV[0-9A-Za-z]{10}$")
_QQ_TARGET_RE = re.compile(r"^(?:qq:)?(private|user|group):([0-9]{1,20})$")
_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})
_DISK_FAIL_BYTES: int = 100 * 1024 * 1024
_DISK_WARN_BYTES: int = 512 * 1024 * 1024
_EXPECTED_V10_TABLES: frozenset[str] = frozenset(
    {
        "schema_version",
        "global_state",
        "scope_runtime_state",
        "token_budget_daily",
        "token_budget_claims",
        "scheduler_runtime_state",
    }
)
_DECLARED_MODULES: tuple[str, ...] = (
    "PIL",
    "httpx",
    "websockets",
    "google.genai",
    "numpy",
    "pypdf",
    "yaml",
    "dotenv",
)
_BILI_COOKIE_INFO_URL = "https://passport.bilibili.com/x/passport-login/web/cookie/info"
_PROBE_SEND_TEXT = "[MUAI doctor probe]"


@dataclass(frozen=True)
class DoctorOptions:
    """解析后的只读诊断选项。"""

    json_output: bool = False
    live: bool = False
    bvid: str = ""
    probe_send: bool = False
    qq_target: str = ""
    confirm_send: bool = False


@dataclass(frozen=True)
class DoctorEnvironment:
    """可注入的离线/在线诊断依赖，供主程序与离线单测零真网复用。"""

    settings: Settings | None = None
    db_path: Path | None = None
    now_ts: int | None = None
    disk_usage_fn: Callable[[Path | str], Any] | None = None
    which_fn: Callable[[str], str | None] | None = None
    find_spec_fn: Callable[[str], Any] | None = None
    http_transport: httpx.AsyncBaseTransport | None = None
    qq_live_probe: Callable[[Settings], Awaitable[DoctorCheckResult]] | None = None
    qq_send_probe: Callable[[Settings, str], Awaitable[DoctorCheckResult]] | None = None
    live_timeout_seconds: float = 5.0


class _DoctorArgumentParser(argparse.ArgumentParser):
    """保持退出码 2 的参数解析器。"""

    def error(self, message: str) -> Any:
        self.print_usage(sys.stderr)
        sys.stderr.write(f"{self.prog}: error: {message}\n")
        raise SystemExit(2)


def _build_parser() -> argparse.ArgumentParser:
    parser = _DoctorArgumentParser(
        prog="doctor.py",
        description="MUAI 只读诊断工具（默认离线、脱敏、零写入）。",
    )
    parser.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        help="以 schema_version=1 JSON 格式输出诊断报告",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="启用显式只读网络探针（QQ 连接回执、B 站凭证/WBI 与可选视频读取）",
    )
    parser.add_argument(
        "--bvid",
        default="",
        metavar="BV...",
        help="仅在 --live 下测试指定 B 站视频详情、字幕与热评读取",
    )
    parser.add_argument(
        "--probe-send",
        action="store_true",
        help="显式启用 QQ 主动发送探针（需同时提供 --live、--qq-target 与 --confirm-send）",
    )
    parser.add_argument(
        "--qq-target",
        default="",
        metavar="TARGET",
        help="QQ 发送探针目标（格式：qq:private:<id> / qq:user:<id> / qq:group:<id>）",
    )
    parser.add_argument(
        "--confirm-send",
        action="store_true",
        help="二次确认允许发送单条 QQ 诊断探针消息",
    )
    return parser


def parse_args(argv: Sequence[str] | None = None) -> DoctorOptions:
    """解析并校验 CLI 参数；非法参数以退出码 2 终止。"""
    parser = _build_parser()
    ns = parser.parse_args(list(argv) if argv is not None else None)
    bvid = str(ns.bvid or "").strip()
    if bvid and not _BVID_RE.fullmatch(bvid):
        parser.error("invalid --bvid format; expected BV followed by 10 alphanumeric characters")
    qq_target = str(ns.qq_target or "").strip()
    if qq_target and not _QQ_TARGET_RE.fullmatch(qq_target):
        parser.error(
            "invalid --qq-target format; expected qq:private:<id>, qq:user:<id>, or qq:group:<id>"
        )
    return DoctorOptions(
        json_output=bool(ns.json_output),
        live=bool(ns.live),
        bvid=bvid,
        probe_send=bool(ns.probe_send),
        qq_target=qq_target,
        confirm_send=bool(ns.confirm_send),
    )


def _check_config(cfg: Settings) -> DoctorCheckResult:
    if not cfg.token_budget_config_valid:
        return DoctorCheckResult(
            name="config",
            status=DoctorStatus.FAIL,
            error_category="token_budget_invalid",
            advice="ensure TOKEN_BUDGET_DAILY_LIMIT is greater than or equal to TOKEN_BUDGET_OWNER_RESERVE",
        )
    if not cfg.env_path.is_file():
        return DoctorCheckResult(
            name="config",
            status=DoctorStatus.WARN,
            error_category="env_file_missing",
            advice="create ChatRobot .env from .env.example before starting service",
        )
    if cfg.llm_provider == "openai_compat":
        if not cfg.openai_compat_base_url or not cfg.openai_compat_api_key:
            return DoctorCheckResult(
                name="config",
                status=DoctorStatus.WARN,
                error_category="openai_compat_incomplete",
                advice="configure OPENAI_COMPAT_BASE_URL and OPENAI_COMPAT_API_KEY in .env",
            )
    elif not cfg.gemini_api_key or cfg.gemini_api_key == "your_gemini_api_key_here":
        return DoctorCheckResult(
            name="config",
            status=DoctorStatus.WARN,
            error_category="llm_api_key_missing",
            advice="configure active LLM provider API key in .env",
        )
    if not cfg.allowed_groups:
        return DoctorCheckResult(
            name="config",
            status=DoctorStatus.WARN,
            error_category="allowed_groups_empty",
            advice="configure ALLOWED_GROUPS to enable group chat replies",
        )
    return DoctorCheckResult(name="config", status=DoctorStatus.PASS)


def _check_paths(cfg: Settings, db_path: Path) -> DoctorCheckResult:
    backup_dir, _ = resolve_backup_dir(db_path)
    required_abs_paths = (
        cfg.runtime_dir,
        cfg.logs_dir,
        cfg.instances_dir,
        cfg.bili_credentials_path,
        db_path,
        backup_dir,
    )
    if any(not (p.is_absolute() or is_cross_platform_absolute(p)) for p in required_abs_paths):
        return DoctorCheckResult(
            name="paths",
            status=DoctorStatus.FAIL,
            error_category="non_absolute_path",
            advice="normalize configured runtime, logs, and backup paths to absolute paths",
        )

    dir_snapshots = (
        inspect_path_readonly(cfg.runtime_dir),
        inspect_path_readonly(cfg.logs_dir),
        inspect_path_readonly(backup_dir),
    )
    for snap in dir_snapshots:
        if snap.exists and not snap.is_dir:
            return DoctorCheckResult(
                name="paths",
                status=DoctorStatus.FAIL,
                error_category="path_not_directory",
                advice="replace conflicting file with a writable directory for runtime, logs, or backups",
            )
        if snap.exists and (not snap.readable or not snap.writable):
            return DoctorCheckResult(
                name="paths",
                status=DoctorStatus.FAIL,
                error_category="path_not_writable",
                advice="grant read and write permissions on runtime, logs, and backup directories",
            )
        if not snap.exists and not snap.nearest_existing_writable:
            return DoctorCheckResult(
                name="paths",
                status=DoctorStatus.FAIL,
                error_category="parent_not_writable",
                advice="grant write permissions on parent directory for runtime, logs, or backups",
            )

    if any(not snap.exists for snap in dir_snapshots):
        return DoctorCheckResult(
            name="paths",
            status=DoctorStatus.WARN,
            error_category="directories_not_initialized",
            advice="runtime, logs, or backup directories do not exist yet and will be created on startup",
        )
    return DoctorCheckResult(name="paths", status=DoctorStatus.PASS)


def _build_sqlite_ro_uri(db_path: Path, *, immutable: bool) -> str:
    uri = db_path.resolve(strict=False).as_uri()
    query = "mode=ro&immutable=1" if immutable else "mode=ro"
    return f"{uri}?{query}"


def _inspect_sqlite_and_risk_readonly(
    db_path: Path,
    *,
    now_ts: int,
) -> tuple[DoctorCheckResult, DoctorCheckResult, DoctorCheckResult]:
    if not db_path.exists():
        return (
            DoctorCheckResult(
                name="sqlite_schema",
                status=DoctorStatus.WARN,
                error_category="database_missing",
                advice="seal instance and initialize SQLite database before startup",
            ),
            DoctorCheckResult(
                name="sqlite_wal",
                status=DoctorStatus.SKIPPED,
                error_category="database_missing",
                advice="initialize SQLite database before checking WAL metadata",
            ),
            DoctorCheckResult(
                name="risk_state",
                status=DoctorStatus.SKIPPED,
                error_category="risk_table_unavailable",
                advice="initialize SQLite database before inspecting risk circuit breakers",
            ),
        )

    db_snap = inspect_path_readonly(db_path)
    if not db_snap.is_file or not db_snap.readable:
        return (
            DoctorCheckResult(
                name="sqlite_schema",
                status=DoctorStatus.FAIL,
                error_category="database_unreadable",
                advice="verify SQLite database file type and read permissions",
            ),
            DoctorCheckResult(
                name="sqlite_wal",
                status=DoctorStatus.SKIPPED,
                error_category="database_unreadable",
                advice="fix database read permissions before inspecting WAL metadata",
            ),
            DoctorCheckResult(
                name="risk_state",
                status=DoctorStatus.SKIPPED,
                error_category="database_unreadable",
                advice="fix database read permissions before inspecting risk circuit breakers",
            ),
        )

    wal_path = db_path.parent / f"{db_path.name}-wal"
    shm_path = db_path.parent / f"{db_path.name}-shm"
    wal_exists = wal_path.exists()
    shm_exists = shm_path.exists()
    # 仅在 WAL 与 SHM 同时存在时采用常规 mode=ro，避免 SQLite 在只读检查时自动创建 WAL/SHM 文件。
    immutable = not (wal_exists and shm_exists)

    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(
            _build_sqlite_ro_uri(db_path, immutable=immutable),
            uri=True,
            timeout=2.0,
        )
        conn.execute("PRAGMA query_only = ON")
        table_rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        table_names = {str(row[0]) for row in table_rows}

        if "schema_version" not in table_names:
            schema_check = DoctorCheckResult(
                name="sqlite_schema",
                status=DoctorStatus.FAIL,
                error_category="schema_uninitialized",
                advice="initialize database schema before running service",
            )
        else:
            ver_row = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
            current_ver = int(ver_row[0]) if ver_row and ver_row[0] is not None else 0
            if current_ver > LATEST_SCHEMA_VERSION:
                schema_check = DoctorCheckResult(
                    name="sqlite_schema",
                    status=DoctorStatus.FAIL,
                    error_category="schema_version_too_new",
                    advice="upgrade codebase or restore a compatible database backup",
                )
            elif current_ver == 0:
                schema_check = DoctorCheckResult(
                    name="sqlite_schema",
                    status=DoctorStatus.FAIL,
                    error_category="schema_uninitialized",
                    advice="initialize database schema before running service",
                )
            elif current_ver < MINIMUM_SUPPORTED_SCHEMA_VERSION:
                schema_check = DoctorCheckResult(
                    name="sqlite_schema",
                    status=DoctorStatus.FAIL,
                    error_category="schema_version_unsupported",
                    advice="migrate or recreate database from a supported baseline",
                )
            elif current_ver < LATEST_SCHEMA_VERSION:
                schema_check = DoctorCheckResult(
                    name="sqlite_schema",
                    status=DoctorStatus.WARN,
                    error_category="schema_upgrade_pending",
                    advice="start service once to run automatic backup and schema upgrade",
                )
            elif not _EXPECTED_V10_TABLES.issubset(table_names):
                schema_check = DoctorCheckResult(
                    name="sqlite_schema",
                    status=DoctorStatus.FAIL,
                    error_category="schema_tables_incomplete",
                    advice="inspect schema v10 tables or restore database from backup",
                )
            else:
                gs_cols = {
                    str(col_row[1])
                    for col_row in conn.execute("PRAGMA table_info(global_state)").fetchall()
                }
                if "affect_flavors_json" not in gs_cols:
                    schema_check = DoctorCheckResult(
                        name="sqlite_schema",
                        status=DoctorStatus.FAIL,
                        error_category="schema_columns_incomplete",
                        advice="inspect global_state.affect_flavors_json column or restore database from backup",
                    )
                else:
                    schema_check = DoctorCheckResult(name="sqlite_schema", status=DoctorStatus.PASS)

        if wal_exists and not shm_exists:
            wal_check = DoctorCheckResult(
                name="sqlite_wal",
                status=DoctorStatus.WARN,
                error_category="wal_without_shm",
                advice="WAL file exists without SHM index; verify previous process exited cleanly",
            )
        else:
            conn.execute("PRAGMA journal_mode").fetchone()
            wal_check = DoctorCheckResult(name="sqlite_wal", status=DoctorStatus.PASS)

        if "scope_runtime_state" not in table_names:
            risk_check = DoctorCheckResult(
                name="risk_state",
                status=DoctorStatus.SKIPPED,
                error_category="risk_table_unavailable",
                advice="upgrade database to schema v6 or newer to inspect risk circuit breakers",
            )
        else:
            open_row = conn.execute(
                "SELECT COUNT(*) FROM scope_runtime_state WHERE breaker_open_until_ts > ?",
                (int(now_ts),),
            ).fetchone()
            open_breakers = int(open_row[0]) if open_row and open_row[0] is not None else 0
            if open_breakers > 0:
                risk_check = DoctorCheckResult(
                    name="risk_state",
                    status=DoctorStatus.WARN,
                    error_category="circuit_breaker_open",
                    advice="one or more platform scopes currently have active risk circuit breakers",
                )
            else:
                risk_check = DoctorCheckResult(name="risk_state", status=DoctorStatus.PASS)

        return schema_check, wal_check, risk_check
    except sqlite3.Error:
        return (
            DoctorCheckResult(
                name="sqlite_schema",
                status=DoctorStatus.FAIL,
                error_category="sqlite_corrupt_or_unreadable",
                advice="verify SQLite database integrity or restore from latest migration backup",
            ),
            DoctorCheckResult(
                name="sqlite_wal",
                status=DoctorStatus.FAIL,
                error_category="sqlite_corrupt_or_unreadable",
                advice="verify SQLite database and WAL integrity before startup",
            ),
            DoctorCheckResult(
                name="risk_state",
                status=DoctorStatus.SKIPPED,
                error_category="sqlite_corrupt_or_unreadable",
                advice="resolve SQLite read failure before inspecting risk circuit breakers",
            ),
        )
    finally:
        if conn is not None:
            conn.close()


def _nearest_existing_dir(path: Path) -> Path:
    probe = path if path.is_dir() else path.parent
    while not probe.exists():
        parent = probe.parent
        if parent == probe:
            break
        probe = parent
    return probe


def _check_disk(
    cfg: Settings,
    db_path: Path,
    *,
    disk_usage_fn: Callable[[Path | str], Any],
) -> DoctorCheckResult:
    target = _nearest_existing_dir(db_path if db_path.parent.exists() else cfg.runtime_dir)
    try:
        usage = disk_usage_fn(target)
        free_bytes = int(usage.free)
    except OSError:
        return DoctorCheckResult(
            name="disk",
            status=DoctorStatus.FAIL,
            error_category="disk_usage_unavailable",
            advice="verify filesystem mount and read permissions for data directory",
        )
    if free_bytes < _DISK_FAIL_BYTES:
        return DoctorCheckResult(
            name="disk",
            status=DoctorStatus.FAIL,
            error_category="disk_space_critical",
            advice="free disk space immediately before running SQLite backups or logs",
        )
    if free_bytes < _DISK_WARN_BYTES:
        return DoctorCheckResult(
            name="disk",
            status=DoctorStatus.WARN,
            error_category="disk_space_low",
            advice="free disk space to keep headroom for logs and migration backups",
        )
    return DoctorCheckResult(name="disk", status=DoctorStatus.PASS)


def _check_publish_gate() -> DoctorCheckResult:
    gate = PublishGate()
    public_scope = SessionScope(
        platform="public_test",
        session_id="public_test:thread:doctor_probe",
        target_id="doctor_probe",
        is_private=False,
        is_public_channel=True,
    )
    pub_res = gate.evaluate(
        public_scope,
        has_reply_text=True,
        split_enabled=True,
    )
    empty_res = gate.evaluate(
        public_scope,
        has_reply_text=False,
        has_sticker=False,
    )
    pass_res = gate.evaluate(
        public_scope,
        has_reply_text=True,
        allow_pass=True,
        is_pass_reply=True,
    )
    valid = (
        pub_res.ok
        and pub_res.value is not None
        and pub_res.value.allowed is True
        and pub_res.value.split_bubbles is False
        and empty_res.ok
        and empty_res.value is not None
        and empty_res.value.allowed is False
        and empty_res.value.reason == "empty"
        and pass_res.ok
        and pass_res.value is not None
        and pass_res.value.allowed is False
        and pass_res.value.reason == "pass"
    )
    if not valid:
        return DoctorCheckResult(
            name="publish_gate",
            status=DoctorStatus.FAIL,
            error_category="publish_gate_invariant_failed",
            advice="verify PublishGate public channel no-split and empty/pass guards",
        )
    return DoctorCheckResult(name="publish_gate", status=DoctorStatus.PASS)


def _check_capabilities(cfg: Settings) -> DoctorCheckResult:
    qq_caps = QQAdapter.capabilities
    bili_caps = BilibiliAdapter.capabilities
    if qq_caps.is_public_channel or not qq_caps.supports_proactive:
        return DoctorCheckResult(
            name="capabilities",
            status=DoctorStatus.FAIL,
            error_category="qq_capability_violation",
            advice="restore QQAdapter private channel and proactive capability flags",
        )
    if not bili_caps.is_public_channel or bili_caps.supports_proactive:
        return DoctorCheckResult(
            name="capabilities",
            status=DoctorStatus.FAIL,
            error_category="bili_capability_violation",
            advice="restore BilibiliAdapter public channel isolation capability flags",
        )
    if cfg.enable_bilibili_adapter and not cfg.bili_dry_run and not cfg.bili_owner_uid:
        return DoctorCheckResult(
            name="capabilities",
            status=DoctorStatus.WARN,
            error_category="bili_live_missing_owner_uid",
            advice="configure BILI_OWNER_UID or keep BILI_DRY_RUN=true before enabling live comments",
        )
    return DoctorCheckResult(name="capabilities", status=DoctorStatus.PASS)


def _check_qq_config(cfg: Settings) -> DoctorCheckResult:
    raw_url = str(cfg.napcat_ws_url or "").strip()
    parsed = urlparse(raw_url)
    host = (parsed.hostname or "").strip().lower()
    if parsed.scheme not in {"ws", "wss"} or not host:
        return DoctorCheckResult(
            name="qq_config",
            status=DoctorStatus.FAIL,
            error_category="qq_ws_url_invalid",
            advice="configure NAPCAT_WS_URL as a valid ws or wss loopback endpoint",
        )
    is_loopback = host in _LOOPBACK_HOSTS
    has_token = bool(str(cfg.napcat_access_token or "").strip())
    if not is_loopback and not has_token:
        return DoctorCheckResult(
            name="qq_config",
            status=DoctorStatus.FAIL,
            error_category="qq_non_loopback_no_auth",
            advice="bind NapCat WebSocket to loopback or configure NAPCAT_ACCESS_TOKEN",
        )
    if not is_loopback:
        return DoctorCheckResult(
            name="qq_config",
            status=DoctorStatus.WARN,
            error_category="qq_non_loopback_url",
            advice="prefer loopback WebSocket address for local NapCat gateway",
        )
    if not has_token:
        return DoctorCheckResult(
            name="qq_config",
            status=DoctorStatus.WARN,
            error_category="qq_auth_token_missing",
            advice="configure NAPCAT_ACCESS_TOKEN to authenticate local NapCat connections",
        )
    return DoctorCheckResult(name="qq_config", status=DoctorStatus.PASS)


async def _default_qq_live_probe(
    cfg: Settings,
    *,
    timeout_seconds: float,
) -> DoctorCheckResult:
    transport = NapCatTransport(cfg.napcat_ws_url, cfg.napcat_access_token)
    client = OneBotClient(transport)
    try:
        await asyncio.wait_for(transport.connect(), timeout=timeout_seconds)
        response = await client.call_api("get_status", {}, timeout=timeout_seconds)
        if response is None:
            return DoctorCheckResult(
                name="qq_live",
                status=DoctorStatus.WARN,
                error_category="qq_echo_timeout",
                advice="verify OneBot v11 WebSocket API responds to get_status echo",
            )
        retcode = response.get("retcode", 0)
        status = str(response.get("status") or "").lower()
        if status == "ok" or retcode == 0:
            return DoctorCheckResult(name="qq_live", status=DoctorStatus.PASS)
        return DoctorCheckResult(
            name="qq_live",
            status=DoctorStatus.WARN,
            error_category="qq_echo_failed",
            advice="verify OneBot v11 gateway health and account online status",
        )
    except Exception as exc:
        status_code = getattr(exc, "status_code", None)
        if status_code is None and hasattr(exc, "response"):
            status_code = getattr(exc.response, "status_code", None)
        if status_code in {401, 403}:
            return DoctorCheckResult(
                name="qq_live",
                status=DoctorStatus.FAIL,
                error_category="qq_auth_rejected",
                advice="check NAPCAT_ACCESS_TOKEN matches NapCat server settings",
            )
        return DoctorCheckResult(
            name="qq_live",
            status=DoctorStatus.WARN,
            error_category="qq_ws_unreachable",
            advice="ensure NapCat WebSocket server is running and reachable",
        )
    finally:
        await client.close()
        await transport.close()


async def _default_qq_send_probe(
    cfg: Settings,
    qq_target: str,
    *,
    timeout_seconds: float,
) -> DoctorCheckResult:
    match = _QQ_TARGET_RE.fullmatch(qq_target.strip())
    if match is None:
        return DoctorCheckResult(
            name="qq_probe_send",
            status=DoctorStatus.FAIL,
            error_category="qq_target_invalid",
            advice="use qq:private:<id>, qq:user:<id>, or qq:group:<id> for --qq-target",
        )
    kind, raw_id = match.group(1), int(match.group(2))
    action = "send_group_msg" if kind == "group" else "send_private_msg"
    id_key = "group_id" if kind == "group" else "user_id"
    transport = NapCatTransport(cfg.napcat_ws_url, cfg.napcat_access_token)
    client = OneBotClient(transport)
    try:
        await asyncio.wait_for(transport.connect(), timeout=timeout_seconds)
        response = await client.call_api(
            action,
            {id_key: raw_id, "message": [{"type": "text", "data": {"text": _PROBE_SEND_TEXT}}]},
            timeout=timeout_seconds,
        )
        if response is not None and (
            str(response.get("status") or "").lower() == "ok" or response.get("retcode") == 0
        ):
            return DoctorCheckResult(name="qq_probe_send", status=DoctorStatus.PASS)
        return DoctorCheckResult(
            name="qq_probe_send",
            status=DoctorStatus.WARN,
            error_category="qq_probe_send_failed",
            advice="verify NapCat connection and target permission for probe send",
        )
    except Exception:
        return DoctorCheckResult(
            name="qq_probe_send",
            status=DoctorStatus.WARN,
            error_category="qq_probe_send_unreachable",
            advice="ensure NapCat WebSocket server is reachable before sending probe",
        )
    finally:
        await client.close()
        await transport.close()


def _check_bili_credentials_offline(
    cfg: Settings,
    *,
    now_ts: int,
) -> tuple[DoctorCheckResult, BiliCredentials | None]:
    cred_path = cfg.bili_credentials_path
    if not cred_path.exists():
        return (
            DoctorCheckResult(
                name="bili_credentials",
                status=DoctorStatus.WARN,
                error_category="missing_credentials",
                advice="run Bilibili QR login if Bilibili features are enabled",
            ),
            None,
        )
    snap = inspect_path_readonly(cred_path)
    if not snap.is_file or not snap.readable:
        return (
            DoctorCheckResult(
                name="bili_credentials",
                status=DoctorStatus.FAIL,
                error_category="credentials_unreadable",
                advice="verify Bilibili credentials file type and read permissions",
            ),
            None,
        )
    try:
        payload = json.loads(cred_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return (
            DoctorCheckResult(
                name="bili_credentials",
                status=DoctorStatus.FAIL,
                error_category="credentials_invalid_json",
                advice="regenerate Bilibili credentials file via QR login",
            ),
            None,
        )
    if not isinstance(payload, dict):
        return (
            DoctorCheckResult(
                name="bili_credentials",
                status=DoctorStatus.FAIL,
                error_category="credentials_invalid_structure",
                advice="regenerate Bilibili credentials JSON object via QR login",
            ),
            None,
        )
    try:
        creds = BiliCredentials.from_dict(payload)
    except (TypeError, ValueError):
        return (
            DoctorCheckResult(
                name="bili_credentials",
                status=DoctorStatus.FAIL,
                error_category="credentials_invalid_fields",
                advice="regenerate Bilibili credentials file via QR login",
            ),
            None,
        )
    if not creds.is_valid():
        return (
            DoctorCheckResult(
                name="bili_credentials",
                status=DoctorStatus.FAIL,
                error_category="credentials_missing_fields",
                advice="re-authenticate Bilibili credentials to populate required cookie fields",
            ),
            None,
        )
    if creds.expires_at > 0 and creds.expires_at <= now_ts:
        return (
            DoctorCheckResult(
                name="bili_credentials",
                status=DoctorStatus.WARN,
                error_category="credentials_expired",
                advice="refresh or re-login Bilibili credentials before enabling live tasks",
            ),
            creds,
        )
    if not creds.refresh_token:
        return (
            DoctorCheckResult(
                name="bili_credentials",
                status=DoctorStatus.WARN,
                error_category="missing_refresh_token",
                advice="re-login via QR code to store a refresh token for automatic renewal",
            ),
            creds,
        )
    return DoctorCheckResult(name="bili_credentials", status=DoctorStatus.PASS), creds


def _classify_http_status(status_code: int) -> tuple[str, str]:
    if status_code == 429:
        return (
            "http_429_rate_limit",
            "Bilibili rate limit hit; retry later with backoff",
        )
    if status_code == 412:
        return (
            "http_412_risk",
            "Bilibili risk control triggered; pause live requests",
        )
    if 500 <= status_code <= 599:
        return (
            "upstream_error",
            "Bilibili upstream server error; retry later",
        )
    return (
        "http_error",
        "unexpected HTTP error from Bilibili endpoint",
    )


async def _check_bili_credentials_live(
    auth: BiliAuthManager | None,
    creds: BiliCredentials | None,
    *,
    http_client: httpx.AsyncClient,
) -> DoctorCheckResult:
    if creds is None or auth is None:
        return DoctorCheckResult(
            name="bili_credentials_live",
            status=DoctorStatus.SKIPPED,
            error_category="missing_credentials",
            advice="provide valid local Bilibili credentials before running live checks",
        )

    headers = auth.build_auth_headers()
    try:
        cookie_resp = await http_client.get(
            _BILI_COOKIE_INFO_URL,
            params={"csrf": creds.bili_jct},
            headers=headers,
        )
    except (httpx.HTTPError, TimeoutError, OSError):
        return DoctorCheckResult(
            name="bili_credentials_live",
            status=DoctorStatus.WARN,
            error_category="network_unavailable",
            advice="check network connectivity to Bilibili passport endpoint",
        )

    if cookie_resp.status_code >= 400:
        category, advice = _classify_http_status(cookie_resp.status_code)
        return DoctorCheckResult(
            name="bili_credentials_live",
            status=DoctorStatus.WARN,
            error_category=category,
            advice=advice,
        )

    try:
        cookie_payload = cookie_resp.json()
        cookie_code = int(cookie_payload.get("code", -1))
    except (ValueError, TypeError, AttributeError):
        return DoctorCheckResult(
            name="bili_credentials_live",
            status=DoctorStatus.WARN,
            error_category="invalid_response",
            advice="verify Bilibili cookie status response format",
        )

    if cookie_code == 429:
        return DoctorCheckResult(
            name="bili_credentials_live",
            status=DoctorStatus.WARN,
            error_category="api_429_rate_limit",
            advice="Bilibili cookie check rate limited; retry later with backoff",
        )
    if cookie_code != 0:
        return DoctorCheckResult(
            name="bili_credentials_live",
            status=DoctorStatus.FAIL,
            error_category="cookie_invalid",
            advice="re-login Bilibili credentials via QR code",
        )

    needs_refresh = bool((cookie_payload.get("data") or {}).get("refresh", False))
    try:
        await auth.get_wbi_keys(http_client, force_refresh=True)
    except httpx.HTTPStatusError as exc:
        category, advice = _classify_http_status(exc.response.status_code)
        return DoctorCheckResult(
            name="bili_credentials_live",
            status=DoctorStatus.WARN,
            error_category=category,
            advice=advice,
        )
    except (httpx.HTTPError, TimeoutError, OSError):
        return DoctorCheckResult(
            name="bili_credentials_live",
            status=DoctorStatus.WARN,
            error_category="network_unavailable",
            advice="check network connectivity to Bilibili nav endpoint",
        )
    except Exception:
        return DoctorCheckResult(
            name="bili_credentials_live",
            status=DoctorStatus.WARN,
            error_category="wbi_fetch_failed",
            advice="verify Bilibili nav endpoint returns valid WBI key metadata",
        )

    if needs_refresh:
        return DoctorCheckResult(
            name="bili_credentials_live",
            status=DoctorStatus.WARN,
            error_category="cookie_refresh_needed",
            advice="refresh Bilibili credentials before cookie expiration",
        )
    return DoctorCheckResult(name="bili_credentials_live", status=DoctorStatus.PASS)


async def _noop_sleep(seconds: float) -> None:
    del seconds


def _classify_readonly_error(exc: Exception, *, fallback_category: str) -> tuple[str, str]:
    if isinstance(exc, ReadOnlyAccessError):
        if exc.status_code == 429 or exc.category in {"http_429", "http_429_rate_limit"}:
            return ("http_429_rate_limit", "Bilibili rate limit hit; retry later with backoff")
        if exc.status_code == 412 or exc.category in {"http_412", "http_412_risk"}:
            return ("http_412_risk", "Bilibili risk control triggered; pause live requests")
        if exc.category in {"timeout", "network_error"}:
            return ("network_unavailable", "check network connectivity to Bilibili API")
        if exc.category == "risk_api_code":
            return ("api_risk_rejected", "Bilibili API rejected request due to risk control")
        return (exc.category or fallback_category, "verify Bilibili read-only endpoint response")
    if isinstance(exc, httpx.HTTPStatusError):
        return _classify_http_status(exc.response.status_code)
    if isinstance(exc, (httpx.HTTPError, TimeoutError, OSError)):
        return ("network_unavailable", "check network connectivity to Bilibili API")
    return (fallback_category, "verify target BVID exists and Bilibili endpoint is reachable")


async def _check_bili_video_live(
    auth: BiliAuthManager | None,
    *,
    bvid: str,
    http_client: httpx.AsyncClient,
) -> DoctorCheckResult:
    if not bvid:
        return DoctorCheckResult(
            name="bili_video",
            status=DoctorStatus.SKIPPED,
            error_category="missing_bvid",
            advice="pass --bvid BV... in --live mode to check video detail, subtitles, and comments",
        )

    executor = ReadOnlyRequestExecutor(
        config=ReadOnlyRateLimitConfig(min_interval_seconds=0.0, max_retries=0),
        sleep=_noop_sleep,
    )
    client = BilibiliClient(
        auth=auth,
        http_client=http_client,
        readonly_executor=executor,
    )
    try:
        info = await client.get_video_info(bvid)
    except Exception as exc:
        category, advice = _classify_readonly_error(exc, fallback_category="video_detail_failed")
        return DoctorCheckResult(
            name="bili_video",
            status=DoctorStatus.WARN,
            error_category=category,
            advice=advice,
        )

    if info.cid > 0:
        try:
            await client.get_video_subtitles(info.bvid, info.cid, aid=info.aid, max_chars=500)
        except Exception as exc:
            category, advice = _classify_readonly_error(
                exc, fallback_category="video_subtitles_failed"
            )
            return DoctorCheckResult(
                name="bili_video",
                status=DoctorStatus.WARN,
                error_category=category,
                advice=advice,
            )

    if info.aid > 0:
        try:
            await client.get_hot_comments(info.aid, limit=5)
        except Exception as exc:
            category, advice = _classify_readonly_error(
                exc, fallback_category="video_comments_failed"
            )
            return DoctorCheckResult(
                name="bili_video",
                status=DoctorStatus.WARN,
                error_category=category,
                advice=advice,
            )

    return DoctorCheckResult(name="bili_video", status=DoctorStatus.PASS)


def _check_media_ffmpeg(*, which_fn: Callable[[str], str | None]) -> DoctorCheckResult:
    if which_fn("ffmpeg"):
        return DoctorCheckResult(name="media_ffmpeg", status=DoctorStatus.PASS)
    return DoctorCheckResult(
        name="media_ffmpeg",
        status=DoctorStatus.WARN,
        error_category="ffmpeg_missing",
        advice="install ffmpeg on PATH if video or audio media processing is required",
    )


def _check_media_dependencies(*, find_spec_fn: Callable[[str], Any]) -> DoctorCheckResult:
    missing: list[str] = []
    for module_name in _DECLARED_MODULES:
        try:
            spec = find_spec_fn(module_name)
        except (ImportError, ValueError):
            spec = None
        if spec is None:
            missing.append(module_name)
    if "PIL" in missing:
        return DoctorCheckResult(
            name="media_dependencies",
            status=DoctorStatus.WARN,
            error_category="pillow_missing",
            advice="install Pillow for image and sticker preprocessing",
        )
    if missing:
        return DoctorCheckResult(
            name="media_dependencies",
            status=DoctorStatus.WARN,
            error_category="optional_dependencies_missing",
            advice="install missing declared Python dependencies from pyproject.toml",
        )
    return DoctorCheckResult(name="media_dependencies", status=DoctorStatus.PASS)


def _check_media_cache_dir(cfg: Settings) -> DoctorCheckResult:
    cache_parent = cfg.runtime_dir
    snap = inspect_path_readonly(cache_parent)
    if snap.exists and not snap.is_dir:
        return DoctorCheckResult(
            name="media_cache_dir",
            status=DoctorStatus.FAIL,
            error_category="cache_parent_not_directory",
            advice="replace conflicting file at runtime cache parent directory",
        )
    if snap.exists and (not snap.readable or not snap.writable):
        return DoctorCheckResult(
            name="media_cache_dir",
            status=DoctorStatus.FAIL,
            error_category="cache_parent_not_writable",
            advice="grant read and write permissions on runtime cache parent directory",
        )
    if not snap.exists:
        if not snap.nearest_existing_writable:
            return DoctorCheckResult(
                name="media_cache_dir",
                status=DoctorStatus.FAIL,
                error_category="cache_parent_not_writable",
                advice="grant write permissions on parent directory of runtime cache",
            )
        return DoctorCheckResult(
            name="media_cache_dir",
            status=DoctorStatus.WARN,
            error_category="cache_parent_missing",
            advice="runtime cache parent directory does not exist yet and will be created on startup",
        )
    return DoctorCheckResult(name="media_cache_dir", status=DoctorStatus.PASS)


def _check_local_perception(
    cfg: Settings,
    *,
    find_spec_fn: Callable[[str], Any],
) -> DoctorCheckResult:
    """只读检查可选本地 ONNX 感知插件依赖与清单（零模型加载、零写盘、零绝对路径泄漏）。"""
    if not cfg.enable_local_perception:
        return DoctorCheckResult(
            name="local_perception",
            status=DoctorStatus.SKIPPED,
            error_category="local_perception_disabled",
            advice="set ENABLE_LOCAL_PERCEPTION=true to enable optional local ONNX perception checks",
        )
    if not cfg.enable_local_embedding and not cfg.enable_local_ocr:
        return DoctorCheckResult(
            name="local_perception",
            status=DoctorStatus.SKIPPED,
            error_category="local_perception_plugins_disabled",
            advice="enable ENABLE_LOCAL_EMBEDDING or ENABLE_LOCAL_OCR to check local ONNX plugins",
        )

    required_modules: list[str] = ["onnxruntime"]
    if cfg.enable_local_embedding:
        required_modules.append("tokenizers")
    if cfg.enable_local_ocr:
        required_modules.append("rapidocr")

    def _has_module(mod_name: str) -> bool:
        try:
            return find_spec_fn(mod_name) is not None
        except (ImportError, ValueError):
            return False

    missing_modules: list[str] = [
        mod_name for mod_name in required_modules if not _has_module(mod_name)
    ]
    if missing_modules:
        return DoctorCheckResult(
            name="local_perception",
            status=DoctorStatus.WARN,
            error_category="local_perception_deps_missing",
            advice='install optional local perception packages via pip install -e ".[local-perception]"',
        )

    enabled_plugins: list[str] = []
    if cfg.enable_local_embedding:
        enabled_plugins.append(PLUGIN_EMBEDDING)
    if cfg.enable_local_ocr:
        enabled_plugins.append(PLUGIN_OCR)

    failed = [
        res
        for plugin_id in enabled_plugins
        if not (res := verify_plugin_manifest(cfg.local_models_dir, plugin_id)).ok
    ]
    if failed:
        has_invalid = any(res.status == "invalid" for res in failed)
        category = (
            "local_perception_manifest_invalid"
            if has_invalid
            else "local_perception_manifest_missing"
        )
        return DoctorCheckResult(
            name="local_perception",
            status=DoctorStatus.WARN,
            error_category=category,
            advice="run python tools/dev_cli.py verify-models to inspect local model manifests and SHA-256 checksums",
        )
    return DoctorCheckResult(name="local_perception", status=DoctorStatus.PASS)


def _check_qq_probe_send_guard(options: DoctorOptions) -> DoctorCheckResult | None:
    if not options.probe_send:
        return DoctorCheckResult(
            name="qq_probe_send",
            status=DoctorStatus.SKIPPED,
            error_category="probe_send_disabled",
            advice="pass --live --probe-send --qq-target <target> --confirm-send to enable QQ send probe",
        )
    if not options.live:
        return DoctorCheckResult(
            name="qq_probe_send",
            status=DoctorStatus.SKIPPED,
            error_category="probe_send_requires_live",
            advice="pass --live together with --probe-send, --qq-target, and --confirm-send",
        )
    if not options.qq_target:
        return DoctorCheckResult(
            name="qq_probe_send",
            status=DoctorStatus.SKIPPED,
            error_category="probe_send_missing_target",
            advice="pass --qq-target <target> together with --confirm-send to authorize probe send",
        )
    if not options.confirm_send:
        return DoctorCheckResult(
            name="qq_probe_send",
            status=DoctorStatus.SKIPPED,
            error_category="probe_send_not_confirmed",
            advice="pass --confirm-send to explicitly authorize sending a QQ probe message",
        )
    return None


async def run_doctor_async(
    options: DoctorOptions | None = None,
    *,
    env: DoctorEnvironment | None = None,
) -> DoctorReport:
    """异步执行完整只读诊断矩阵并返回脱敏 `DoctorReport`。"""
    opts = options or DoctorOptions()
    deps = env or DoctorEnvironment()
    cfg = deps.settings if deps.settings is not None else Settings()
    db_path = deps.db_path if deps.db_path is not None else (cfg.active_instance_dir / "memory.db")
    now_ts = int(deps.now_ts if deps.now_ts is not None else time.time())
    disk_usage_fn = deps.disk_usage_fn or shutil.disk_usage
    which_fn = deps.which_fn or shutil.which
    find_spec_fn = deps.find_spec_fn or importlib.util.find_spec

    checks: list[DoctorCheckResult] = [
        _check_config(cfg),
        _check_paths(cfg, db_path),
    ]

    schema_check, wal_check, risk_check = _inspect_sqlite_and_risk_readonly(
        db_path,
        now_ts=now_ts,
    )
    checks.extend(
        [
            schema_check,
            wal_check,
            _check_disk(cfg, db_path, disk_usage_fn=disk_usage_fn),
            risk_check,
            _check_publish_gate(),
            _check_capabilities(cfg),
            _check_qq_config(cfg),
        ]
    )

    if opts.live:
        if deps.qq_live_probe is not None:
            qq_live_check = await deps.qq_live_probe(cfg)
        else:
            qq_live_check = await _default_qq_live_probe(
                cfg,
                timeout_seconds=deps.live_timeout_seconds,
            )
    else:
        qq_live_check = DoctorCheckResult(
            name="qq_live",
            status=DoctorStatus.SKIPPED,
            error_category="offline_mode",
            advice="pass --live to verify NapCat WebSocket connectivity and OneBot echo",
        )
    checks.append(qq_live_check)

    probe_guard = _check_qq_probe_send_guard(opts)
    if probe_guard is not None:
        checks.append(probe_guard)
    elif deps.qq_send_probe is not None:
        checks.append(await deps.qq_send_probe(cfg, opts.qq_target))
    else:
        checks.append(
            await _default_qq_send_probe(
                cfg,
                opts.qq_target,
                timeout_seconds=deps.live_timeout_seconds,
            )
        )

    bili_offline_check, creds = _check_bili_credentials_offline(cfg, now_ts=now_ts)
    checks.append(bili_offline_check)

    if opts.live:
        bili_auth = BiliAuthManager(cfg.bili_credentials_path) if creds is not None else None
        async with httpx.AsyncClient(
            headers=dict(DEFAULT_BILI_HEADERS),
            timeout=deps.live_timeout_seconds,
            transport=deps.http_transport,
        ) as http_client:
            checks.append(
                await _check_bili_credentials_live(bili_auth, creds, http_client=http_client)
            )
            checks.append(
                await _check_bili_video_live(
                    bili_auth,
                    bvid=opts.bvid,
                    http_client=http_client,
                )
            )
    else:
        checks.append(
            DoctorCheckResult(
                name="bili_credentials_live",
                status=DoctorStatus.SKIPPED,
                error_category="offline_mode",
                advice="pass --live to check Bilibili cookie status and WBI keys",
            )
        )
        checks.append(
            DoctorCheckResult(
                name="bili_video",
                status=DoctorStatus.SKIPPED,
                error_category="offline_mode",
                advice="pass --live --bvid BV... to check Bilibili video detail, subtitles, and comments",
            )
        )

    checks.extend(
        [
            _check_media_ffmpeg(which_fn=which_fn),
            _check_media_dependencies(find_spec_fn=find_spec_fn),
            _check_media_cache_dir(cfg),
            _check_local_perception(cfg, find_spec_fn=find_spec_fn),
        ]
    )

    mode = DoctorMode.LIVE if opts.live else DoctorMode.OFFLINE
    return DoctorReport(mode=mode, checks=tuple(checks))


def run_doctor(
    options: DoctorOptions | None = None,
    *,
    env: DoctorEnvironment | None = None,
) -> DoctorReport:
    """同步包装执行只读诊断矩阵。"""
    return asyncio.run(run_doctor_async(options, env=env))


def main(
    argv: Sequence[str] | None = None,
    *,
    env: DoctorEnvironment | None = None,
) -> int:
    """CLI 入口：返回固定退出码 0（无 FAIL）/ 1（有 FAIL）/ 2（参数错误）。"""
    try:
        options = parse_args(argv)
    except SystemExit as exc:
        code = exc.code
        return int(code) if isinstance(code, int) else 2

    report = run_doctor(options, env=env)
    output = report.to_json() if options.json_output else report.format_text()
    print(output)
    return report.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
