"""MUAI 预设蓝图加载、试聊预览（preview）、实例封存（seal）与防篡改校验（verify_snapshot）。

核心设计原则：
- 蓝图（presets/<preset_name>/preset.md）与生命实例（instances/<instance_id>/id_snapshot.md）严格分离；
- `preview` 仅在内存中解析预设，不创建正式实例目录、不落库；
- `seal` 克隆源预设正文并写入封存时间戳与 SHA-256 指纹，随后设为只读；
- 修改源 `preset.md` 绝不影响已封存实例；篡改 `id_snapshot.md` 立即触发 `SnapshotTamperedError`。
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import sqlite3
import stat
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

logger = logging.getLogger(__name__)

_INSTANCE_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SEAL_HEADER_PATTERN = re.compile(
    r"^<!--\s*MUAI_SEALED_SNAPSHOT\n(?P<meta>.*?)\n-->\n(?P<payload>.*)$",
    re.DOTALL,
)
_FRONTMATTER_PATTERN = re.compile(
    r"^---\s*\n(?P<front>.*?)\n---\s*\n?(?P<body>.*)$",
    re.DOTALL,
)
_CONTRAST_SECTION_PATTERN = re.compile(
    r"(?:^|\n)(【参考语气[^\n】]*】)\s*\n(?P<contrast>.*)$",
    re.DOTALL,
)


class InstanceManagerError(ValueError):
    """实例管理基础异常。"""


class SnapshotTamperedError(InstanceManagerError):
    """已封存的 `id_snapshot.md` 指纹校验失败或头部损坏。"""


@dataclass(frozen=True)
class PresetKnobs:
    """先天底色 6 组粗粒度旋钮系数。"""

    mood_baseline: float = 60.0
    mood_sensitivity: float = 0.60
    energy_drain_rate: float = 1.0
    energy_recover_rate: float = 1.0
    sleep_hours: tuple[int, int] = (1, 8)
    proactive_level: float = 0.40
    ignored_backoff_threshold: int = 2
    curiosity_ratio: float = 0.30
    mild_dissent_level: float = 0.40
    reply_conciseness: float = 0.75
    diary_tone: str = "calm_brief"
    video_focus: str = "details_and_mood"
    owner_dm_leniency: float = 0.60

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> PresetKnobs:
        data = raw or {}

        def _clamp_float(key: str, default: float, lo: float, hi: float) -> float:
            val = data.get(key, default)
            try:
                num = float(val)
            except (TypeError, ValueError):
                num = default
            return max(lo, min(hi, num))

        def _clamp_int(key: str, default: int, lo: int, hi: int) -> int:
            val = data.get(key, default)
            try:
                num = int(val)
            except (TypeError, ValueError):
                num = default
            return max(lo, min(hi, num))

        raw_sleep = data.get("sleep_hours", (1, 8))
        sleep_pair = (1, 8)
        if isinstance(raw_sleep, (list, tuple)) and len(raw_sleep) == 2:
            try:
                start_h = max(0, min(23, int(raw_sleep[0])))
                end_h = max(0, min(23, int(raw_sleep[1])))
                sleep_pair = (start_h, end_h)
            except (TypeError, ValueError):
                pass

        return cls(
            mood_baseline=_clamp_float("mood_baseline", 60.0, 0.0, 100.0),
            mood_sensitivity=_clamp_float("mood_sensitivity", 0.60, 0.1, 1.5),
            energy_drain_rate=_clamp_float("energy_drain_rate", 1.0, 0.5, 1.5),
            energy_recover_rate=_clamp_float("energy_recover_rate", 1.0, 0.5, 1.5),
            sleep_hours=sleep_pair,
            proactive_level=_clamp_float("proactive_level", 0.40, 0.0, 1.0),
            ignored_backoff_threshold=_clamp_int("ignored_backoff_threshold", 2, 1, 5),
            curiosity_ratio=_clamp_float("curiosity_ratio", 0.30, 0.0, 1.0),
            mild_dissent_level=_clamp_float("mild_dissent_level", 0.40, 0.0, 1.0),
            reply_conciseness=_clamp_float("reply_conciseness", 0.75, 0.0, 1.0),
            diary_tone=str(data.get("diary_tone", "calm_brief")).strip() or "calm_brief",
            video_focus=str(data.get("video_focus", "details_and_mood")).strip() or "details_and_mood",
            owner_dm_leniency=_clamp_float("owner_dm_leniency", 0.60, 0.0, 1.0),
        )


@dataclass(frozen=True)
class PresetData:
    """解析后的声明式预设蓝图对象。"""

    preset_id: str
    version: str
    display_name: str
    aliases: tuple[str, ...] = ()
    baseline_model_note: str = ""
    knobs: PresetKnobs = field(default_factory=PresetKnobs)
    cue_overrides: dict[str, tuple[str, ...]] = field(default_factory=dict)
    body: str = ""
    habits_section: str = ""
    contrast_pairs_section: str = ""
    source_path: Path | None = None


@dataclass(frozen=True)
class SealedSnapshot:
    """已校验通过的实例封存快照。"""

    instance_id: str
    instance_dir: Path
    snapshot_path: Path
    sealed_at: str
    sha256: str
    preset: PresetData


def _normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _compute_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def parse_preset_sections(body: str) -> tuple[str, str]:
    """将预设 Markdown 正文拆分为 `(习惯与行为段, 参考语气对照段)`。"""
    cleaned = _normalize_newlines(body).strip()
    if not cleaned:
        return "", ""

    match = _CONTRAST_SECTION_PATTERN.search(cleaned)
    if not match:
        return cleaned, ""

    habits = cleaned[: match.start()].strip()
    contrast = match.group("contrast").strip()
    return habits, contrast


def parse_preset_text(
    raw_text: str,
    *,
    source_path: Path | None = None,
    fallback_preset_id: str | None = None,
) -> PresetData:
    """解析 `preset.md` 原文（YAML frontmatter + Markdown 正文）。"""
    normalized = _normalize_newlines(raw_text).lstrip("\ufeff")
    match = _FRONTMATTER_PATTERN.match(normalized)
    if not match:
        # WP-3 slim persona_core.md is intentionally plain Markdown. Only an
        # explicitly named persona.md or sealed id_snapshot.md gets compatibility
        # defaults. Bare input strings remain rejected by the original contract.
        if source_path is None or source_path.name not in {"persona.md", "id_snapshot.md"}:
            raise InstanceManagerError("预设文件缺少合法的 YAML frontmatter（需由 --- 包裹）")
        inferred_id = (fallback_preset_id or source_path.parent.name).strip()
        meta: dict[str, Any] = {
            "persona_id": inferred_id,
            "display_name": "暮暮" if inferred_id == "mumu" else inferred_id,
            "version": "v0.4.0",
        }
        body = normalized.strip()
    else:
        try:
            meta = yaml.safe_load(match.group("front")) or {}
        except yaml.YAMLError as exc:
            raise InstanceManagerError(f"解析预设 YAML frontmatter 失败: {exc}") from exc
        body = match.group("body").strip()

    if not isinstance(meta, dict):
        raise InstanceManagerError("预设 YAML frontmatter 顶层必须为键值映射")

    preset_id = str(meta.get("persona_id") or meta.get("preset_id") or "").strip()
    display_name = str(meta.get("display_name", "")).strip()
    if not preset_id:
        raise InstanceManagerError("人设 frontmatter 缺少必填字段 persona_id（或兼容字段 preset_id）")
    if not display_name:
        raise InstanceManagerError("人设 frontmatter 缺少必填字段 display_name")

    version = str(meta.get("version", "v0.4.0")).strip() or "v0.4.0"
    raw_aliases: object = meta.get("aliases") or []
    if isinstance(raw_aliases, str):
        aliases = tuple(a.strip() for a in raw_aliases.split(",") if a.strip())
    elif isinstance(raw_aliases, list):
        aliases = tuple(str(a).strip() for a in raw_aliases if str(a).strip())
    else:
        aliases = ()

    raw_cues: object = meta.get("cue_overrides") or {}
    cue_overrides: dict[str, tuple[str, ...]] = {}
    if isinstance(raw_cues, dict):
        for level, entries in raw_cues.items():
            key = str(level).strip().upper()
            if not key:
                continue
            if isinstance(entries, list):
                items = tuple(str(item).strip() for item in entries if str(item).strip())
                if items:
                    cue_overrides[key] = items
            elif isinstance(entries, str) and entries.strip():
                cue_overrides[key] = (entries.strip(),)

    habits_section, contrast_pairs_section = parse_preset_sections(body)

    return PresetData(
        preset_id=preset_id,
        version=version,
        display_name=display_name,
        aliases=aliases,
        baseline_model_note=str(meta.get("baseline_model_note", "")).strip(),
        knobs=PresetKnobs.from_dict(meta.get("knobs") if isinstance(meta.get("knobs"), dict) else None),
        cue_overrides=cue_overrides,
        body=body,
        habits_section=habits_section,
        contrast_pairs_section=contrast_pairs_section,
        source_path=source_path,
    )


class InstanceManager:
    """管理 `personas/` 人设蓝图与 `instances/` 封存生命实例。"""

    def __init__(self, personas_dir: Path | str, instances_dir: Path | str) -> None:
        self.personas_dir = Path(personas_dir)
        self.presets_dir = self.personas_dir  # 兼容别名
        self.instances_dir = Path(instances_dir)

    def _resolve_preset_path(self, persona_ref: str | Path) -> Path:
        if isinstance(persona_ref, Path):
            if persona_ref.is_file():
                return persona_ref
            for fname in ("persona.md", "preset.md"):
                candidate = persona_ref / fname
                if candidate.is_file():
                    return candidate
            raise FileNotFoundError(f"未找到人设文件: {persona_ref}")

        direct = Path(persona_ref)
        if direct.is_file():
            return direct
        name = str(persona_ref).strip()
        for fname in ("persona.md", "preset.md"):
            named = self.personas_dir / name / fname
            if named.is_file():
                return named
        raise FileNotFoundError(f"未找到人设 `{persona_ref}`（期望路径: {self.personas_dir / name / 'persona.md'}）")

    @staticmethod
    def _validate_instance_id(instance_id: str) -> str:
        cleaned = str(instance_id).strip()
        if not _INSTANCE_ID_PATTERN.match(cleaned):
            raise InstanceManagerError(
                f"非法的 instance_id: {instance_id!r}（仅允许字母、数字、点、下划线与连字符）"
            )
        return cleaned

    def list_presets(self) -> list[str]:
        """列出 `personas/` 下所有包含 `persona.md`（或兼容 `preset.md`）的人设目录名。"""
        if not self.personas_dir.is_dir():
            return []
        return sorted(
            child.name
            for child in self.personas_dir.iterdir()
            if child.is_dir() and ((child / "persona.md").is_file() or (child / "preset.md").is_file())
        )

    def preview(self, preset_ref: str | Path) -> PresetData:
        """试聊预览期：仅在内存中解析预设，不创建任何实例目录或数据库文件。"""
        preset_path = self._resolve_preset_path(preset_ref)
        raw_text = preset_path.read_text(encoding="utf-8")
        return parse_preset_text(raw_text, source_path=preset_path)

    def seal(
        self,
        preset_ref: str | Path,
        instance_id: str,
        *,
        legacy_db_path: Path | str | None = None,
    ) -> SealedSnapshot:
        """正式封存实例：克隆源预设为只读 `id_snapshot.md`，写入时间戳与 SHA-256 指纹。

        若传入存在的 `legacy_db_path`，则使用 SQLite 在线备份 API 无损复制到
        `instances/<instance_id>/Memory.db`，原库保持不变。
        """
        clean_id = self._validate_instance_id(instance_id)
        preset_path = self._resolve_preset_path(preset_ref)
        raw_payload = _normalize_newlines(preset_path.read_text(encoding="utf-8")).lstrip("\ufeff")
        preset = parse_preset_text(raw_payload, source_path=preset_path)

        instance_dir = self.instances_dir / clean_id
        snapshot_path = instance_dir / "id_snapshot.md"
        if snapshot_path.exists():
            raise FileExistsError(f"实例 `{clean_id}` 已封存，严禁覆盖既有 id_snapshot.md")

        instance_dir.mkdir(parents=True, exist_ok=True)
        (instance_dir / "knowledge" / "auto_learned").mkdir(parents=True, exist_ok=True)
        (instance_dir / "snapshots").mkdir(parents=True, exist_ok=True)

        sealed_at = datetime.now(UTC).replace(microsecond=0).isoformat()
        digest = _compute_sha256(raw_payload)
        sealed_content = (
            "<!-- MUAI_SEALED_SNAPSHOT\n"
            f"instance_id: {clean_id}\n"
            f"preset_id: {preset.preset_id}\n"
            f"sealed_at: {sealed_at}\n"
            f"sha256: {digest}\n"
            "-->\n"
            f"{raw_payload}"
        )
        with snapshot_path.open("w", encoding="utf-8", newline="\n") as fp:
            fp.write(sealed_content)
        self._set_readonly(snapshot_path)

        if legacy_db_path is not None:
            src_db = Path(legacy_db_path)
            dst_db = instance_dir / "memory.db"
            if src_db.is_file() and not dst_db.exists():
                self._copy_sqlite_losslessly(src_db, dst_db)

        return SealedSnapshot(
            instance_id=clean_id,
            instance_dir=instance_dir,
            snapshot_path=snapshot_path,
            sealed_at=sealed_at,
            sha256=digest,
            preset=parse_preset_text(
                raw_payload,
                source_path=snapshot_path,
                fallback_preset_id=preset.preset_id,
            ),
        )

    def verify_snapshot(self, instance_id_or_path: str | Path) -> SealedSnapshot:
        """校验 `id_snapshot.md` 的封存头与 SHA-256 指纹；任何篡改立即抛 `SnapshotTamperedError`。"""
        if isinstance(instance_id_or_path, Path):
            snapshot_path = (
                instance_id_or_path
                if instance_id_or_path.is_file()
                else instance_id_or_path / "id_snapshot.md"
            )
            instance_dir = snapshot_path.parent
            expected_id = instance_dir.name
        else:
            clean_id = self._validate_instance_id(instance_id_or_path)
            instance_dir = self.instances_dir / clean_id
            snapshot_path = instance_dir / "id_snapshot.md"
            expected_id = clean_id

        if not snapshot_path.is_file():
            raise SnapshotTamperedError(f"未找到封存快照: {snapshot_path}")

        content = _normalize_newlines(snapshot_path.read_text(encoding="utf-8")).lstrip("\ufeff")
        match = _SEAL_HEADER_PATTERN.match(content)
        if not match:
            raise SnapshotTamperedError(f"快照缺少合法的 MUAI_SEALED_SNAPSHOT 封存头: {snapshot_path}")

        meta: dict[str, str] = {}
        for line in match.group("meta").splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                meta[k.strip()] = v.strip()

        recorded_sha = meta.get("sha256", "").lower()
        sealed_at = meta.get("sealed_at", "")
        recorded_id = meta.get("instance_id", "")
        if not re.fullmatch(r"[0-9a-f]{64}", recorded_sha):
            raise SnapshotTamperedError(f"快照 SHA-256 指纹格式无效: {snapshot_path}")
        if not sealed_at:
            raise SnapshotTamperedError(f"快照缺少封存时间戳 sealed_at: {snapshot_path}")
        if recorded_id and recorded_id != expected_id:
            raise SnapshotTamperedError(
                f"快照 instance_id 不匹配（记录={recorded_id!r}, 目录={expected_id!r}）"
            )

        payload = match.group("payload")
        actual_sha = _compute_sha256(payload)
        if actual_sha != recorded_sha:
            raise SnapshotTamperedError(
                f"检测到 id_snapshot.md 被篡改（期望={recorded_sha[:12]}..., 实际={actual_sha[:12]}...）"
            )

        preset = parse_preset_text(
            payload,
            source_path=snapshot_path,
            fallback_preset_id=meta.get("preset_id") or None,
        )
        return SealedSnapshot(
            instance_id=recorded_id or expected_id,
            instance_dir=instance_dir,
            snapshot_path=snapshot_path,
            sealed_at=sealed_at,
            sha256=actual_sha,
            preset=preset,
        )

    @staticmethod
    def _set_readonly(path: Path) -> None:
        try:
            os.chmod(path, stat.S_IREAD | stat.S_IRGRP | stat.S_IROTH)
        except OSError as exc:
            logger.warning("设置只读权限失败（将继续保留指纹校验）: %s", exc)

    @staticmethod
    def _copy_sqlite_losslessly(src_db: Path, dst_db: Path) -> None:
        src_conn = sqlite3.connect(str(src_db))
        try:
            dst_conn = sqlite3.connect(str(dst_db))
            try:
                src_conn.backup(dst_conn)
            finally:
                dst_conn.close()
        finally:
            src_conn.close()
        logger.info("已无损复制旧库至实例目录: %s -> %s", src_db, dst_db)
