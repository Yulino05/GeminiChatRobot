"""版本更新日志热读取、意图检测与 CLI 同步工具（完全解耦，可被机器人热读也可命令行独立运行）。

命令行用法（在 ChatRobot 或仓库根目录运行）：
  1. 查看最近更新记录：
     python ChatRobot/src/core/changelog_tool.py list 5

  2. 手动记录一次新更新（自动递增小版本号并写入仓库 docs/UPDATELOG.md，机器人热生效）：
     python ChatRobot/src/core/changelog_tool.py add "新增xxx能力" "支持了A" "优化了B"

  3. 从最近 Git 提交 / 工作区改动快速生成一条更新记录：
     python ChatRobot/src/core/changelog_tool.py from-git --title "本次代码同步"
"""

from __future__ import annotations

import argparse
import re
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

# === 更新日志模板、意图识别与 Git 同步常数 ===
# 新建 UPDATELOG.md 时写入的文件头注释说明
_DEFAULT_HEADER: str = (
    "# MUAI（暮暮）版本更新日志\n"
    "# 说明：\n"
    "# - 本文件支持热读取（修改保存后立即生效，无需重启机器人）。\n"
    "# - 新版本请写在最上方；也可以用 `python src/core/changelog_tool.py add ...` 自动追加。\n"
    "# - 格式：## 版本号 | YYYY-MM-DD | 更新主题（下一行起用 `- ` 列出要点）\n"
)
# 本地 0 Token 判定「用户在询问更新/版本/新功能」的直击关键词表
_UPDATE_QUERY_KEYWORDS: tuple[str, ...] = (
    "更新了什么",
    "更新了啥",
    "最近更新",
    "这次更新",
    "刚更新",
    "更新内容",
    "更新日志",
    "新功能",
    "新技能",
    "新特性",
    "升级了什么",
    "升级了啥",
    "版本更新",
    "什么版本",
    "当前版本",
    "版本号",
    "改了什么",
    "改了啥",
    "有什么改动",
    "有什么变化",
    "多了什么功能",
    "多了啥功能",
    "学会了什么新",
    "学会了啥新",
    "修了什么",
    "修了啥",
    "changelog",
)
# 覆盖更自然口语问法的更新查询正则表达式集合
_UPDATE_QUERY_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(最近|刚刚|这次|今天|上次).{0,6}(更新|升级|改动|优化|修复|新增|加了|改版)"),
    re.compile(r"(更新|升级|改版|迭代).{0,6}(什么|啥|哪些|了吗|日志|记录|内容)"),
    re.compile(
        r"(你|暮暮|极其猫|及其猫|机器人).{0,6}(变了|进化|多了|新增|学会).{0,4}(什么|啥|哪些)"
    ),
)
# 解析语义化版本号（如 `v0.1.6`）用于自动递增补丁位
_SEMVER_RE = re.compile(r"^(v?)(\d+)\.(\d+)\.(\d+)$", re.IGNORECASE)
# 兼容括号日期写法（如 `v0.1.6 (2026-12-23) 标题`）的标题解析正则
_PAREN_HEADING_RE = re.compile(r"^([^\s(（]+)\s*[(（](\d{4}-\d{2}-\d{2})[)）]\s*(.*)$")
# 调用本地 git 命令的最大等待秒数，防止子进程卡死
_GIT_CMD_TIMEOUT_SECONDS: float = 5.0
# 同步 Git 工作区改动时需过滤的本地敏感/运行时文件路径关键词
_SENSITIVE_PATH_TOKENS: tuple[str, ...] = (
    ".env",
    "memory.db",
    "knowledge.db",
    "bot.log",
    "bot.lock",
    "bot.pid",
)


@dataclass
class ChangelogEntry:
    version: str
    date: str
    title: str
    items: list[str] = field(default_factory=list)


def bump_patch_version(version: str) -> str:
    """将 v0.1.6 自动递增为 v0.1.7；无法解析时返回 v0.1.1。"""
    clean = (version or "").strip()
    m = _SEMVER_RE.match(clean)
    if not m:
        return "v0.1.1"
    prefix = m.group(1) or "v"
    major, minor, patch = int(m.group(2)), int(m.group(3)), int(m.group(4))
    return f"{prefix}{major}.{minor}.{patch + 1}"


def parse_changelog_markdown(raw_text: str) -> list[ChangelogEntry]:
    """解析 Markdown 更新日志（兼容 `## v0.1.6 | 2026-12-23 | 标题` 与 `## v0.1.6 (2026-12-23) 标题`）。"""
    entries: list[ChangelogEntry] = []
    current: ChangelogEntry | None = None

    for raw_line in (raw_text or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("<!--"):
            continue
        if line.startswith("## "):
            heading = line[3:].strip()
            if "|" in heading or "｜" in heading:
                parts = [p.strip() for p in heading.replace("｜", "|").split("|")]
                ver = parts[0] if len(parts) >= 1 else ""
                date_str = parts[1] if len(parts) >= 2 else ""
                title = parts[2] if len(parts) >= 3 else ""
            else:
                m = _PAREN_HEADING_RE.match(heading)
                if m:
                    ver, date_str, title = m.group(1), m.group(2), m.group(3).strip()
                else:
                    ver, date_str, title = "", "", heading
            current = ChangelogEntry(version=ver, date=date_str, title=title, items=[])
            entries.append(current)
            continue

        if current is None:
            continue
        if line.startswith(("- ", "* ", "• ")):
            item_text = line[2:].strip()
            if item_text:
                current.items.append(item_text)

    return entries


def format_entry_markdown(entry: ChangelogEntry) -> str:
    """将单条更新记录渲染为标准 Markdown 区块。"""
    header_parts = [p for p in (entry.version, entry.date, entry.title) if p]
    header = "## " + " | ".join(header_parts)
    lines = [header]
    for item in entry.items:
        clean = item.strip().lstrip("-*• ").strip()
        if clean:
            lines.append(f"- {clean}")
    return "\n".join(lines)


def _infer_repo_root(changelog_path: Path) -> Path:
    """从更新日志所在目录向上探测 Git 仓库根目录。"""
    resolved = changelog_path.resolve()
    for parent in (resolved.parent, *resolved.parents):
        if (parent / ".git").exists():
            return parent
    return resolved.parent


class ChangelogManager:
    """热读取、检索与追加维护机器人版本更新日志。"""

    def __init__(
        self,
        changelog_path: Path | str,
        repo_root: Path | str | None = None,
    ) -> None:
        self.changelog_path = Path(changelog_path)
        self.repo_root = (
            Path(repo_root) if repo_root is not None else _infer_repo_root(self.changelog_path)
        )
        self._cached_sig: tuple[int, int] | None = None
        self._cached_entries: list[ChangelogEntry] = []

    def load_entries(self) -> list[ChangelogEntry]:
        """热读取版本更新日志（默认仓库 docs/UPDATELOG.md），文件变更时自动刷新缓存。"""
        if not self.changelog_path.is_file():
            self._cached_sig = None
            self._cached_entries = []
            return []
        try:
            st = self.changelog_path.stat()
            sig = (st.st_mtime_ns, st.st_size)
            if sig == self._cached_sig:
                return list(self._cached_entries)
            raw = self.changelog_path.read_text(encoding="utf-8")
        except OSError:
            return []
        entries = parse_changelog_markdown(raw)
        self._cached_sig = sig
        self._cached_entries = entries
        return list(entries)

    def get_latest(self, limit: int = 3) -> list[ChangelogEntry]:
        entries = self.load_entries()
        return entries[: max(1, limit)]

    def get_current_version(
        self,
        *,
        strip_v: bool = True,
        default: str = "0.0.0",
    ) -> str:
        """返回更新日志最新条目的纯版本号（默认去掉前导 v，如 `0.2.1`）。"""
        latest = self.get_latest(limit=1)
        if not latest or not latest[0].version:
            return default
        ver = latest[0].version.strip()
        if strip_v and ver[:1].lower() == "v":
            ver = ver[1:].strip()
        return ver or default

    def get_current_version_label(self) -> str:
        latest = self.get_latest(limit=1)
        if not latest:
            return "未记录"
        e = latest[0]
        if e.version and e.title:
            return f"{e.version}（{e.title}）"
        return e.version or e.title or "未记录"

    @staticmethod
    def is_update_query(text: str) -> bool:
        """本地 0 Token 意图判断：用户是否在询问机器人最近更新了什么/有哪些新功能。"""
        clean = (text or "").strip()
        if not clean:
            return False
        lowered = clean.lower()
        if any(kw in lowered for kw in _UPDATE_QUERY_KEYWORDS):
            return True
        return any(pat.search(clean) for pat in _UPDATE_QUERY_PATTERNS)

    def format_for_prompt(self, limit: int = 4) -> str:
        """按需格式化最近 N 条更新日志注入 Prompt（平时闲聊不调用，0 Token 损耗）。"""
        entries = self.get_latest(limit=limit)
        if not entries:
            return ""
        lines: list[str] = [
            "【你最近的版本更新日志（这是你真实经历的功能升级记录；回答关于更新/新功能/版本问题时请据此按当前人设口吻自然简洁介绍，不要编造未记录的功能）】"
        ]
        for idx, e in enumerate(entries):
            badge = " ★最新" if idx == 0 else ""
            head = " ".join(p for p in (e.version, f"({e.date})" if e.date else "", e.title) if p)
            lines.append(f"▼ {head}{badge}")
            for it in e.items[:6]:
                lines.append(f"  - {it}")
        return "\n".join(lines)

    def format_for_command(self, limit: int = 5) -> str:
        """格式化供 `/更新日志` 直接回复的清爽版本清单（0 Token）。"""
        entries = self.get_latest(limit=limit)
        if not entries:
            return "更新日志里还是空的呢~ 管理员可运行 `src/core/changelog_tool.py` 记录哦！"
        lines: list[str] = [f"【近期版本更新日志（最新 {len(entries)} 条）】"]
        for idx, e in enumerate(entries):
            badge = " ★最新" if idx == 0 else ""
            head = " | ".join(p for p in (e.version, e.date, e.title) if p)
            lines.append(f"\n{idx + 1}. {head}{badge}")
            for it in e.items:
                lines.append(f"  • {it}")
        return "\n".join(lines)

    def append_entry(
        self,
        *,
        title: str,
        items: Sequence[str],
        version: str = "",
        date_str: str = "",
    ) -> ChangelogEntry:
        """在更新日志最上方插入一条新版本记录（自动递增版本号、补齐今日日期，立即热生效）。"""
        clean_title = (title or "").strip()[:60] or "日常优化更新"
        clean_items = [str(it).strip().lstrip("-*• ").strip() for it in items if str(it).strip()]
        if not clean_items:
            clean_items = [clean_title]

        existing = self.load_entries()
        final_version = (version or "").strip()
        if not final_version:
            final_version = bump_patch_version(existing[0].version) if existing else "v0.1.1"
        final_date = (date_str or "").strip() or datetime.now().strftime("%Y-%m-%d")

        entry = ChangelogEntry(
            version=final_version,
            date=final_date,
            title=clean_title,
            items=clean_items,
        )
        new_block = format_entry_markdown(entry)

        self.changelog_path.parent.mkdir(parents=True, exist_ok=True)
        if self.changelog_path.is_file():
            raw = self.changelog_path.read_text(encoding="utf-8")
            # 保留文件开头注释说明，将新版本插到第一条 `## ` 之前
            first_sec = re.search(r"(?m)^##\s+", raw)
            if first_sec:
                prefix = raw[: first_sec.start()].rstrip()
                rest = raw[first_sec.start() :].lstrip()
                updated = f"{prefix}\n\n{new_block}\n\n{rest}".rstrip() + "\n"
            else:
                prefix = raw.rstrip() or _DEFAULT_HEADER.rstrip()
                updated = f"{prefix}\n\n{new_block}\n"
        else:
            updated = f"{_DEFAULT_HEADER.rstrip()}\n\n{new_block}\n"

        self.changelog_path.write_text(updated, encoding="utf-8")
        self._cached_sig = None  # 立即失效缓存
        return entry

    def capture_git_updates(self, max_commits: int = 5) -> tuple[list[str], list[str]]:
        """读取仓库最近 Git 提交与当前工作区改动文件（自动过滤敏感路径）。"""
        commits: list[str] = []
        changed_files: list[str] = []
        cwd = str(self.repo_root) if self.repo_root.is_dir() else None

        try:
            res = subprocess.run(
                [
                    "git",
                    "-c",
                    "core.quotepath=false",
                    "log",
                    f"-n{max(1, max_commits)}",
                    "--pretty=format:%h %ad %s",
                    "--date=short",
                ],
                cwd=cwd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=_GIT_CMD_TIMEOUT_SECONDS,
            )
            if res.returncode == 0:
                commits = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
        except (OSError, subprocess.SubprocessError):
            pass

        try:
            res_st = subprocess.run(
                ["git", "-c", "core.quotepath=false", "status", "--short"],
                cwd=cwd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=_GIT_CMD_TIMEOUT_SECONDS,
            )
            if res_st.returncode == 0:
                for ln in res_st.stdout.splitlines():
                    raw = ln.strip()
                    if not raw:
                        continue
                    lowered = raw.lower()
                    if any(skip in lowered for skip in _SENSITIVE_PATH_TOKENS):
                        continue
                    changed_files.append(raw)
        except (OSError, subprocess.SubprocessError):
            pass

        return commits, changed_files

    def sync_from_git(
        self,
        *,
        title: str = "",
        version: str = "",
        max_commits: int = 5,
        include_working_tree: bool = True,
    ) -> ChangelogEntry | None:
        """从 Git 提交或当前工作区改动自动生成一条更新记录并写入更新日志文件。"""
        commits, changed_files = self.capture_git_updates(max_commits=max_commits)
        existing_raw = (
            self.changelog_path.read_text(encoding="utf-8") if self.changelog_path.is_file() else ""
        )

        items: list[str] = []
        if include_working_tree and changed_files:
            file_names = [line.split(maxsplit=1)[-1].strip() for line in changed_files[:8]]
            items.append(f"本次改动文件：{'、'.join(file_names)}")

        for line in commits:
            commit_hash = line.split(maxsplit=1)[0]
            if commit_hash and commit_hash in existing_raw:
                continue
            items.append(f"提交 {line}")

        if not items:
            return None

        final_title = (title or "").strip() or "Git 更新同步"
        return self.append_entry(title=final_title, items=items, version=version)


def _default_changelog_path() -> Path:
    """统一复用 `core.config.CHANGELOG_PATH`（避免路径多处硬编码）。"""
    try:
        from core.config import CHANGELOG_PATH

        return CHANGELOG_PATH
    except Exception:
        return Path(__file__).resolve().parent.parent.parent.parent / "docs" / "UPDATELOG.md"


def get_current_version(
    changelog_path: Path | str | None = None,
    *,
    strip_v: bool = True,
    default: str = "0.0.0",
) -> str:
    """从更新日志动态读取当前版本号（作为全项目唯一版本真相源）。"""
    path = Path(changelog_path) if changelog_path is not None else _default_changelog_path()
    return ChangelogManager(path).get_current_version(strip_v=strip_v, default=default)


# 供 pyproject.toml (setuptools dynamic version) 与包元数据直接引用的当前版本号
__version__: str = get_current_version()


def _cli_main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="MUAI（暮暮）版本更新日志管理工具（修改后机器人无需重启即可热感知）",
    )
    parser.add_argument(
        "--file",
        default=str(_default_changelog_path()),
        help="更新日志文件路径（默认仓库 docs/UPDATELOG.md）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_ver = sub.add_parser("version", help="输出当前日志中的最新版本号")
    p_ver.add_argument("--plain", action="store_true", help="去掉前导 v（输出如 0.2.1）")
    p_ver.add_argument("--label", action="store_true", help="输出带更新主题的完整版本标签")

    p_list = sub.add_parser("list", help="查看最近更新记录")
    p_list.add_argument("limit", nargs="?", type=int, default=5, help="显示条数（默认 5）")

    p_add = sub.add_parser("add", help="新增一条更新记录（自动递增版本号）")
    p_add.add_argument("title", help="本次更新主题")
    p_add.add_argument("items", nargs="*", help="具体更新要点（可传多个参数）")
    p_add.add_argument("--version", default="", help="手动指定版本号（留空自动 +0.0.1）")
    p_add.add_argument("--date", default="", help="日期 YYYY-MM-DD（留空默认今天）")

    p_git = sub.add_parser("from-git", help="从近期 Git 提交/当前改动生成一条更新记录")
    p_git.add_argument("--title", default="", help="本次更新主题（默认：Git 更新同步）")
    p_git.add_argument("--version", default="", help="手动指定版本号（留空自动 +0.0.1）")
    p_git.add_argument("--commits", type=int, default=5, help="扫描最近提交数（默认 5）")
    p_git.add_argument(
        "--no-working-tree", action="store_true", help="仅读取已提交 commit，不包含未提交改动"
    )

    args = parser.parse_args(argv)
    mgr = ChangelogManager(Path(args.file))

    if args.command == "version":
        if args.label:
            print(mgr.get_current_version_label())
        else:
            print(mgr.get_current_version(strip_v=bool(args.plain)))
        return 0

    if args.command == "list":
        print(mgr.format_for_command(limit=args.limit))
        return 0

    if args.command == "add":
        entry = mgr.append_entry(
            title=args.title,
            items=args.items,
            version=args.version,
            date_str=args.date,
        )
        print(
            f"已写入新版本：{entry.version} | {entry.date} | {entry.title}（共 {len(entry.items)} 条要点）"
        )
        return 0

    if args.command == "from-git":
        git_entry = mgr.sync_from_git(
            title=args.title,
            version=args.version,
            max_commits=args.commits,
            include_working_tree=not args.no_working_tree,
        )
        if git_entry is None:
            print("没有发现新的 Git 提交或工作区改动，未写入重复记录。")
            return 0
        print(
            f"已从 Git 同步版本：{git_entry.version} | {git_entry.date} | "
            f"{git_entry.title}（共 {len(git_entry.items)} 条要点）"
        )
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(_cli_main())
