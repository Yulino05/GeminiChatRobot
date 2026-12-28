"""数据轨 D1 只读计数盘点离线工具（零运行时耦合、零写盘、零隐私/正文输出）。

职责与边界：
- 仅通过 `sqlite3.connect(f"file:{path}?mode=ro", uri=True)` 只读打开目标 SQLite 数据库，
  并调用 `sqlite3.Connection.backup()` 复制到内存快照库后执行聚合计数（兼容 WAL 模式，绝不写入源库、绝不裸拷贝 WAL）；
- 按 `(platform, session_kind, role)` 分组统计消息规模，确保历史 `bilibili:group:<oid>` 与 `qq:group:*`
  及 `bilibili:thread:*` 严格分离，不混入 QQ 群聊训练语料计数；
- 严格遵守隐私硬红线：标准输出、错误输出与 `--json` 输出均只含脱敏聚合计数与匿名群规模序号（`G1`、`G2`…），
  绝不输出任何消息正文、昵称、摘要文本、原始会话 ID、群号、QQ 号或 B 站 UID；
- 不依赖任何在线模型、网络接口或运行时单例配置；
- 对外入口：`EXIT_OK`、`EXIT_AUDIT_ERROR`、`EXIT_USAGE_ERROR`、`AUDIT_TABLE_COUNT_KEYS`、
  `MessageBucketCount`、`UsableGroupTextCount`、`DailyMessageCount`、`GroupSizeRankCount`、
  `DataAuditReport`、`audit_database`、`main`。

用法（在 `ChatRobot/` 目录下执行）：
  python tools/ml_data_audit.py --db instances/mumu_main/memory.db
  python tools/ml_data_audit.py --db instances/mumu_main/memory.db --json
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import time
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn, TextIO

_TOOLS_DIR = Path(__file__).resolve().parent
_CHATROBOT_ROOT = _TOOLS_DIR.parent
_SRC_DIR = _CHATROBOT_ROOT / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from core.identifiers import (  # noqa: E402
    SessionKind,
    extract_platform,
    get_session_kind,
    normalize_session_id,
    normalize_user_id,
)
from core.memory.migrations import get_schema_version  # noqa: E402

EXIT_OK: int = 0
EXIT_AUDIT_ERROR: int = 1
EXIT_USAGE_ERROR: int = 2

AUDIT_TABLE_COUNT_KEYS: tuple[str, ...] = (
    "summaries",
    "self_timeline",
    "owner_memories",
    "user_profiles",
    "media_cache",
    "scope_runtime_state",
    "outbound_intents",
)

_SAFE_PLATFORM_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_SAFE_EVENT_TYPE_RE = re.compile(r"^[a-z][a-z0-9_]{0,47}$")
_KNOWN_ROLES: frozenset[str] = frozenset({"user", "assistant", "model", "system", "tool"})


class AuditDatabaseError(RuntimeError):
    """只读打开、内存备份或统计查询失败异常（映射为退出码 1）。"""


@dataclass(frozen=True)
class MessageBucketCount:
    """按 `(platform, session_kind, role)` 分组的脱敏消息与去重会话/用户计数。"""

    platform: str
    session_kind: str
    role: str
    rows: int
    distinct_sessions: int
    distinct_users: int

    def to_dict(self) -> dict[str, str | int]:
        return {
            "platform": self.platform,
            "session_kind": self.session_kind,
            "role": self.role,
            "rows": self.rows,
            "distinct_sessions": self.distinct_sessions,
            "distinct_users": self.distinct_users,
        }


@dataclass(frozen=True)
class UsableGroupTextCount:
    """按平台分组的群聊（`session_kind == 'group'` 且 `role == 'user'`）可用短文本长度阶梯计数。"""

    platform: str
    total_rows: int
    len_ge_4: int
    len_ge_15: int

    def to_dict(self) -> dict[str, str | int]:
        return {
            "platform": self.platform,
            "total_rows": self.total_rows,
            "len_ge_4": self.len_ge_4,
            "len_ge_15": self.len_ge_15,
        }


@dataclass(frozen=True)
class DailyMessageCount:
    """QQ 群聊用户消息按本地日历日的每日条数统计。"""

    local_date: str
    rows: int

    def to_dict(self) -> dict[str, str | int]:
        return {
            "local_date": self.local_date,
            "rows": self.rows,
        }


@dataclass(frozen=True)
class GroupSizeRankCount:
    """匿名化 QQ 群聊用户消息规模分布（以 `G1`、`G2`… 替代真实群号）。"""

    rank_label: str
    rows: int

    def to_dict(self) -> dict[str, str | int]:
        return {
            "rank_label": self.rank_label,
            "rows": self.rows,
        }


@dataclass(frozen=True)
class DataAuditReport:
    """D1 只读数据盘点完整脱敏报告。"""

    schema_version: int
    messages_by_platform_kind_role: tuple[MessageBucketCount, ...]
    usable_group_text: tuple[UsableGroupTextCount, ...]
    daily_qq_group_user_messages: tuple[DailyMessageCount, ...]
    qq_group_size_ranks: tuple[GroupSizeRankCount, ...]
    table_counts: dict[str, int]
    timeline_by_type: dict[str, int]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "messages_by_platform_kind_role": [
                item.to_dict() for item in self.messages_by_platform_kind_role
            ],
            "usable_group_text": [item.to_dict() for item in self.usable_group_text],
            "daily_qq_group_user_messages": [
                item.to_dict() for item in self.daily_qq_group_user_messages
            ],
            "qq_group_size_ranks": [item.to_dict() for item in self.qq_group_size_ranks],
            "table_counts": dict(self.table_counts),
            "timeline_by_type": dict(self.timeline_by_type),
        }


def _build_readonly_uri(db_path: Path) -> str:
    """构造跨平台安全的 SQLite 只读文件 URI（支持含空格或特殊字符的 Windows/POSIX 路径）。"""
    resolved = db_path.resolve()
    uri_base = resolved.as_uri()
    if not uri_base.startswith("file:"):
        uri_base = f"file:{resolved}"
    return f"{uri_base}?mode=ro"


def _open_readonly_memory_snapshot(db_path: Path) -> sqlite3.Connection:
    """以 `mode=ro` 只读连接源库并通过 `Connection.backup()` 复制到独立 `:memory:` 连接。"""
    ro_uri = _build_readonly_uri(db_path)
    src_conn = sqlite3.connect(ro_uri, uri=True, timeout=10.0)
    try:
        mem_conn = sqlite3.connect(":memory:")
        try:
            src_conn.backup(mem_conn)
        except Exception:
            mem_conn.close()
            raise
    finally:
        src_conn.close()
    mem_conn.row_factory = sqlite3.Row
    return mem_conn


def _sanitize_platform_token(raw_platform: str) -> str:
    cleaned = (raw_platform or "").strip().lower()
    if _SAFE_PLATFORM_RE.fullmatch(cleaned):
        return cleaned
    return "other"


def _sanitize_role_token(raw_role: str) -> str:
    cleaned = (raw_role or "").strip().lower()
    if cleaned in _KNOWN_ROLES:
        return cleaned
    return "other"


def _sanitize_event_type_token(raw_event_type: str) -> str:
    cleaned = (raw_event_type or "").strip().lower()
    if _SAFE_EVENT_TYPE_RE.fullmatch(cleaned):
        return cleaned
    return "other"


def _classify_session(raw_session_id: str) -> tuple[str, str, str]:
    """返回 `(safe_platform, session_kind_str, normalized_session_key)`。"""
    cleaned = (raw_session_id or "").strip()
    if not cleaned:
        return "other", "unknown", ""
    try:
        norm_sid = normalize_session_id(cleaned)
        kind = get_session_kind(norm_sid).value
        plat = _sanitize_platform_token(extract_platform(norm_sid))
        return plat, kind, norm_sid
    except ValueError:
        plat = _sanitize_platform_token(extract_platform(cleaned, default="other"))
        return plat, "unknown", cleaned


def _default_local_date(ts: int) -> str:
    safe_ts = max(0, int(ts))
    return time.strftime("%Y-%m-%d", time.localtime(safe_ts))


def audit_database(
    db_path: Path | str,
    *,
    local_date_fn: Callable[[int], str] | None = None,
) -> DataAuditReport:
    """对目标 SQLite 数据库执行零写盘只读备份与聚合计数盘点。"""
    path = Path(db_path)
    if not path.exists() or not path.is_file():
        raise FileNotFoundError("目标数据库文件不存在或不是普通文件")

    date_formatter = local_date_fn or _default_local_date
    try:
        snapshot = _open_readonly_memory_snapshot(path)
    except sqlite3.Error as exc:
        raise AuditDatabaseError(f"只读打开或备份 SQLite 失败 ({type(exc).__name__})") from exc

    try:
        existing_tables = {
            str(row["name"])
            for row in snapshot.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        if "messages" not in existing_tables:
            raise AuditDatabaseError("目标 SQLite 缺少核心 messages 表")

        schema_ver = get_schema_version(snapshot)

        bucket_rows: dict[tuple[str, str, str], int] = defaultdict(int)
        bucket_sessions: dict[tuple[str, str, str], set[str]] = defaultdict(set)
        bucket_users: dict[tuple[str, str, str], set[str]] = defaultdict(set)

        usable_totals: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0])
        daily_qq_counts: dict[str, int] = defaultdict(int)
        qq_group_counts: dict[str, int] = defaultdict(int)

        cursor = snapshot.execute(
            "SELECT session_id, user_id, role, content, created_at FROM messages ORDER BY id ASC"
        )
        for row in cursor:
            raw_sid = str(row["session_id"] or "")
            raw_uid = str(row["user_id"] or "")
            role = _sanitize_role_token(str(row["role"] or ""))
            trimmed_len = len(str(row["content"] or "").strip())
            created_at = int(row["created_at"] or 0)

            platform, session_kind, norm_sid = _classify_session(raw_sid)
            norm_uid = (
                normalize_user_id(raw_uid, default_platform=platform)
                if raw_uid.strip() and platform != "other"
                else raw_uid.strip()
            )

            key = (platform, session_kind, role)
            bucket_rows[key] += 1
            if norm_sid:
                bucket_sessions[key].add(norm_sid)
            if norm_uid:
                bucket_users[key].add(norm_uid)

            if session_kind == SessionKind.GROUP.value and role == "user":
                counts = usable_totals[platform]
                counts[0] += 1
                if trimmed_len >= 4:
                    counts[1] += 1
                if trimmed_len >= 15:
                    counts[2] += 1

                if platform == "qq":
                    local_day = date_formatter(created_at)
                    daily_qq_counts[local_day] += 1
                    if norm_sid:
                        qq_group_counts[norm_sid] += 1

        messages_summary = tuple(
            MessageBucketCount(
                platform=plat,
                session_kind=kind,
                role=role_name,
                rows=bucket_rows[(plat, kind, role_name)],
                distinct_sessions=len(bucket_sessions[(plat, kind, role_name)]),
                distinct_users=len(bucket_users[(plat, kind, role_name)]),
            )
            for (plat, kind, role_name) in sorted(bucket_rows.keys())
        )

        usable_summary = tuple(
            UsableGroupTextCount(
                platform=plat,
                total_rows=vals[0],
                len_ge_4=vals[1],
                len_ge_15=vals[2],
            )
            for plat, vals in sorted(usable_totals.items())
        )

        daily_summary = tuple(
            DailyMessageCount(local_date=day, rows=cnt)
            for day, cnt in sorted(daily_qq_counts.items())
        )

        sorted_qq_groups = sorted(
            qq_group_counts.items(),
            key=lambda item: (-item[1], item[0]),
        )
        rank_summary = tuple(
            GroupSizeRankCount(rank_label=f"G{idx}", rows=cnt)
            for idx, (_sid, cnt) in enumerate(sorted_qq_groups, start=1)
        )

        table_counts: dict[str, int] = {}
        for table_name in AUDIT_TABLE_COUNT_KEYS:
            if table_name in existing_tables:
                cnt_row = snapshot.execute(f"SELECT COUNT(*) FROM {table_name}").fetchone()
                table_counts[table_name] = int(cnt_row[0]) if cnt_row is not None else 0
            else:
                table_counts[table_name] = 0

        timeline_counts: dict[str, int] = defaultdict(int)
        if "self_timeline" in existing_tables:
            tl_rows = snapshot.execute(
                "SELECT event_type, COUNT(*) AS cnt FROM self_timeline GROUP BY event_type"
            ).fetchall()
            for tl_row in tl_rows:
                safe_type = _sanitize_event_type_token(str(tl_row["event_type"] or ""))
                timeline_counts[safe_type] += int(tl_row["cnt"] or 0)

        return DataAuditReport(
            schema_version=schema_ver,
            messages_by_platform_kind_role=messages_summary,
            usable_group_text=usable_summary,
            daily_qq_group_user_messages=daily_summary,
            qq_group_size_ranks=rank_summary,
            table_counts=table_counts,
            timeline_by_type=dict(sorted(timeline_counts.items())),
        )
    except AuditDatabaseError:
        raise
    except sqlite3.Error as exc:
        raise AuditDatabaseError(f"执行盘点统计查询失败 ({type(exc).__name__})") from exc
    finally:
        snapshot.close()


def format_human_report(report: DataAuditReport) -> str:
    """将脱敏盘点报告格式化为人类可读终端摘要（不含任何正文、昵称或原始 ID）。"""
    lines: list[str] = [
        "=== MUAI D1 只读数据盘点报告 ===",
        f"schema_version: {report.schema_version}",
        "",
        "[messages_by_platform_kind_role]",
    ]
    if report.messages_by_platform_kind_role:
        for b in report.messages_by_platform_kind_role:
            lines.append(
                f"  - {b.platform}:{b.session_kind}:{b.role} | "
                f"rows={b.rows}, distinct_sessions={b.distinct_sessions}, "
                f"distinct_users={b.distinct_users}"
            )
    else:
        lines.append("  (empty)")

    lines.append("")
    lines.append("[usable_group_text]")
    if report.usable_group_text:
        for u in report.usable_group_text:
            lines.append(
                f"  - {u.platform} | total_rows={u.total_rows}, "
                f"len_ge_4={u.len_ge_4}, len_ge_15={u.len_ge_15}"
            )
    else:
        lines.append("  (empty)")

    lines.append("")
    lines.append("[qq_group_size_ranks]")
    if report.qq_group_size_ranks:
        for r in report.qq_group_size_ranks:
            lines.append(f"  - {r.rank_label}: rows={r.rows}")
    else:
        lines.append("  (empty)")

    lines.append("")
    lines.append("[daily_qq_group_user_messages]")
    if report.daily_qq_group_user_messages:
        for d in report.daily_qq_group_user_messages:
            lines.append(f"  - {d.local_date}: rows={d.rows}")
    else:
        lines.append("  (empty)")

    lines.append("")
    lines.append("[table_counts]")
    for table_name, cnt in report.table_counts.items():
        lines.append(f"  - {table_name}: {cnt}")

    lines.append("")
    lines.append("[timeline_by_type]")
    if report.timeline_by_type:
        for ev_type, cnt in report.timeline_by_type.items():
            lines.append(f"  - {ev_type}: {cnt}")
    else:
        lines.append("  (empty)")

    return "\n".join(lines)


class _SilentArgumentParser(argparse.ArgumentParser):
    """捕获参数解析错误并统一以退出码 2 返回，便于单元测试与 CLI 一致处理。"""

    def error(self, message: str) -> NoReturn:
        raise ValueError(message)


def _build_parser() -> argparse.ArgumentParser:
    parser = _SilentArgumentParser(
        prog="ml_data_audit.py",
        description="MUAI 数据轨 D1 只读计数盘点工具（零写盘、零正文/原始 ID 输出）。",
    )
    parser.add_argument(
        "--db",
        required=True,
        help="目标 SQLite 数据库文件路径（必填，以只读 URI + backup 内存快照读取）。",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="输出机器可读 JSON。",
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    local_date_fn: Callable[[int], str] | None = None,
) -> int:
    """CLI 主入口：返回明确退出码（0 成功 / 2 参数错误或文件不存在 / 1 打开、备份或查询异常）。"""
    out = stdout if stdout is not None else sys.stdout
    err = stderr if stderr is not None else sys.stderr
    parser = _build_parser()

    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else EXIT_USAGE_ERROR
        return EXIT_OK if code == 0 else EXIT_USAGE_ERROR
    except ValueError:
        err.write("参数错误：请提供有效的 --db <path>（可选 --json）。\n")
        return EXIT_USAGE_ERROR

    raw_db = str(getattr(args, "db", "") or "").strip()
    if not raw_db:
        err.write("参数错误：--db 路径不能为空。\n")
        return EXIT_USAGE_ERROR

    db_path = Path(raw_db)
    if not db_path.exists() or not db_path.is_file():
        err.write("目标数据库文件不存在或不是普通文件。\n")
        return EXIT_USAGE_ERROR

    try:
        report = audit_database(db_path, local_date_fn=local_date_fn)
    except FileNotFoundError:
        err.write("目标数据库文件不存在或不是普通文件。\n")
        return EXIT_USAGE_ERROR
    except Exception as exc:
        err.write(f"只读盘点失败（{type(exc).__name__}）。\n")
        return EXIT_AUDIT_ERROR

    if args.as_json:
        out.write(json.dumps(report.to_dict(), ensure_ascii=False, indent=2) + "\n")
    else:
        out.write(format_human_report(report) + "\n")
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
