"""MUAI Phase 5：实例自我知识库、共同记忆维护（prepare → validate → commit）与快照回滚。

边界说明：
- 仅管理 `instances/<instance_id>/knowledge/auto_learned/` 与 `instances/<instance_id>/snapshots/`；
- 与外部领域技能向量库（`ChatRobot/knowledge/` -> `Knowledge.db`）严格解耦，零 Embedding 依赖；
- 所有写入遵循 `prepare -> validate -> commit` 管线与 `os.replace` 原子写盘，绝不物理删除旧笔记。
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import time
import zipfile
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from core.memory.living_memory_store import compute_content_hash

logger = logging.getLogger(__name__)

VALID_REASON_TAGS: frozenset[str] = frozenset(
    {"trivial_chat", "already_covered", "unverified_rumor", "shared_memory", "useful_reference"}
)
VALID_ACTIONS: frozenset[str] = frozenset({"ignore", "create", "update", "deprecate"})
VALID_CATEGORIES: frozenset[str] = frozenset({"shared_events", "memes", "references", "general"})
VALID_TRUST_LEVELS: frozenset[str] = frozenset({"high", "medium", "shared_experience", "low"})

TRUST_RANK: dict[str, int] = {
    "high": 3,
    "shared_experience": 3,
    "medium": 2,
    "low": 1,
}

# 原生 Structured Outputs Schema（对应 MUAI_PLAN.md Phase 5）
KNOWLEDGE_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "reason_tag": {
            "type": "STRING",
            "enum": [
                "trivial_chat",
                "already_covered",
                "unverified_rumor",
                "shared_memory",
                "useful_reference",
            ],
        },
        "action": {
            "type": "STRING",
            "enum": ["ignore", "create", "update", "deprecate"],
        },
        "category": {
            "type": "STRING",
            "enum": ["shared_events", "memes", "references", "general"],
        },
        "title": {"type": "STRING"},
        "content": {"type": "STRING"},
        "replace_target": {"type": "STRING", "nullable": True},
    },
    "required": ["reason_tag", "action", "category", "title", "content"],
}

StructuredCaller = Callable[[str, dict[str, Any]], Awaitable[Any]]

_FRONTMATTER_RE = re.compile(r"^---\s*\n(?P<front>.*?)\n---\s*\n?(?P<body>.*)$", re.DOTALL)
_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]")


@dataclass(frozen=True)
class KnowledgeNote:
    id: str
    title: str
    category: str
    source_trust: str
    source_ref: str
    status: str  # active | deprecated
    updated_at: str
    replace_target: str | None
    content: str
    file_path: Path


@dataclass(frozen=True)
class KnowledgeDecision:
    reason_tag: str
    action: str
    category: str
    title: str
    content: str
    source_trust: str
    source_ref: str
    replace_target: str | None = None
    rejected_reason: str = ""


@dataclass(frozen=True)
class SnapshotInfo:
    snapshot_id: str
    path: Path
    size_bytes: int
    created_at: int


def _tokenize(text: str) -> set[str]:
    return {tok.lower() for tok in _TOKEN_RE.findall(text or "") if tok.strip()}


def compute_note_content_hash(note: KnowledgeNote) -> str:
    """计算知识笔记正文的稳定规范化内容哈希（空正文返回空串，绝不参与墓碑哈希匹配）。"""
    clean_content = (note.content or "").strip()
    return compute_content_hash(clean_content) if clean_content else ""


def _atomic_write_text(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", suffix=".md", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fp:
            fp.write(content)
        os.replace(str(tmp_path), str(target))
    except Exception:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def _parse_note_file(path: Path) -> KnowledgeNote | None:
    try:
        raw = path.read_text(encoding="utf-8").replace("\r\n", "\n").lstrip("\ufeff")
    except OSError:
        return None
    match = _FRONTMATTER_RE.match(raw)
    if not match:
        return None
    try:
        meta = yaml.safe_load(match.group("front")) or {}
    except yaml.YAMLError:
        return None
    if not isinstance(meta, dict):
        return None

    note_id = str(meta.get("id") or path.stem).strip()
    title = str(meta.get("title") or note_id).strip()
    category = str(meta.get("category") or path.parent.name).strip()
    if category not in VALID_CATEGORIES:
        category = "general"
    trust = str(meta.get("source_trust") or "low").strip()
    if trust not in VALID_TRUST_LEVELS:
        trust = "low"
    status = str(meta.get("status") or "active").strip().lower()
    if status not in {"active", "deprecated"}:
        status = "active"

    return KnowledgeNote(
        id=note_id,
        title=title,
        category=category,
        source_trust=trust,
        source_ref=str(meta.get("source_ref") or "").strip(),
        status=status,
        updated_at=str(meta.get("updated_at") or "").strip(),
        replace_target=str(meta["replace_target"]).strip() if meta.get("replace_target") else None,
        content=match.group("body").strip(),
        file_path=path,
    )


def _format_note_markdown(
    *,
    note_id: str,
    title: str,
    category: str,
    source_trust: str,
    source_ref: str,
    status: str,
    updated_at: str,
    replace_target: str | None,
    content: str,
) -> str:
    front = {
        "id": note_id,
        "title": title,
        "category": category,
        "source_trust": source_trust,
        "source_ref": source_ref,
        "status": status,
        "updated_at": updated_at,
        "replace_target": replace_target,
    }
    yaml_text = yaml.safe_dump(front, allow_unicode=True, sort_keys=False).strip()
    return f"---\n{yaml_text}\n---\n\n{content.strip()}\n"


class KnowledgeMaintainer:
    """管理实例自我知识笔记（Markdown + YAML）、安全写入管线与 zip 快照回滚。"""

    def __init__(
        self,
        instance_dir: Path | str,
        prompt_path: Path | str,
        *,
        persona_name: str = "伙伴",
    ) -> None:
        self.instance_dir = Path(instance_dir)
        self.notes_dir = self.instance_dir / "knowledge" / "auto_learned"
        self.snapshots_dir = self.instance_dir / "snapshots"
        self.prompt_path = Path(prompt_path)
        self.persona_name = persona_name
        self.notes_dir.mkdir(parents=True, exist_ok=True)
        self.snapshots_dir.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def filter_notes(
        notes: Sequence[KnowledgeNote],
        *,
        is_blocked: Callable[[KnowledgeNote], bool] | None = None,
    ) -> list[KnowledgeNote]:
        """按只读谓词过滤知识笔记（例如屏蔽命中 `memory_tombstones` 的条目），绝不物理删除文件。"""
        if is_blocked is None:
            return list(notes)
        return [note for note in notes if not is_blocked(note)]

    def load_all_notes(
        self,
        *,
        include_deprecated: bool = False,
        is_blocked: Callable[[KnowledgeNote], bool] | None = None,
    ) -> list[KnowledgeNote]:
        notes: list[KnowledgeNote] = []
        if not self.notes_dir.is_dir():
            return notes
        for md_file in sorted(self.notes_dir.rglob("*.md")):
            note = _parse_note_file(md_file)
            if note is None:
                continue
            if not include_deprecated and note.status == "deprecated":
                continue
            if is_blocked is not None and is_blocked(note):
                continue
            notes.append(note)
        return notes

    def get_note_by_id(self, note_id: str) -> KnowledgeNote | None:
        target = (note_id or "").strip()
        if not target:
            return None
        for note in self.load_all_notes(include_deprecated=True):
            if note.id == target:
                return note
        return None

    def search(
        self,
        query: str,
        *,
        limit: int = 5,
        include_deprecated: bool = False,
        category: str | None = None,
        is_blocked: Callable[[KnowledgeNote], bool] | None = None,
    ) -> list[KnowledgeNote]:
        """按可信度等级（high/shared_experience > medium > low）与词元/FTS 相关性排序检索。"""
        candidates = self.load_all_notes(
            include_deprecated=include_deprecated,
            is_blocked=is_blocked,
        )
        if category and category in VALID_CATEGORIES:
            candidates = [n for n in candidates if n.category == category]
        if not candidates:
            return []

        q_tokens = _tokenize(query)
        scored: list[tuple[float, int, str, KnowledgeNote]] = []
        for note in candidates:
            trust_rank = TRUST_RANK.get(note.source_trust, 1)
            if not q_tokens:
                scored.append((float(trust_rank), trust_rank, note.updated_at, note))
                continue
            doc_tokens = _tokenize(f"{note.title} {note.content}")
            overlap = len(q_tokens & doc_tokens)
            if overlap <= 0:
                continue
            relevance = overlap / max(1, len(q_tokens))
            # 可信度主序 + 词元相关性加权
            total_score = trust_rank * 2.0 + relevance * 3.0
            scored.append((total_score, trust_rank, note.updated_at, note))

        scored.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
        return [item[3] for item in scored[: max(1, int(limit))]]

    def render_prompt(
        self,
        *,
        raw_content: str,
        source_trust: str,
        source_ref: str,
        similar_notes: list[KnowledgeNote],
    ) -> str:
        raw_tpl = self.prompt_path.read_text(encoding="utf-8")
        if similar_notes:
            sim_text = "\n".join(
                f"- [id={n.id} | category={n.category} | trust={n.source_trust}] {n.title}: {n.content[:120]}"
                for n in similar_notes
            )
        else:
            sim_text = "（暂无相似旧笔记）"

        return (
            raw_tpl.replace("{{persona_name}}", self.persona_name)
            .replace("{{source_trust}}", source_trust)
            .replace("{{source_ref}}", source_ref)
            .replace("{{raw_content}}", (raw_content or "").strip())
            .replace("{{existing_similar_chunks}}", sim_text)
            .strip()
        )

    async def prepare(
        self,
        *,
        raw_content: str,
        source_trust: str,
        source_ref: str,
        llm_caller: StructuredCaller,
    ) -> dict[str, Any]:
        """阶段 1（prepare）：本地查重带入相似旧笔记并调用原生 Schema 模型。"""
        similar = self.search(raw_content, limit=4, include_deprecated=False)
        prompt = self.render_prompt(
            raw_content=raw_content,
            source_trust=source_trust,
            source_ref=source_ref,
            similar_notes=similar,
        )
        proposal = await llm_caller(prompt, KNOWLEDGE_SCHEMA)
        return proposal if isinstance(proposal, dict) else {}

    def validate(
        self,
        proposal: dict[str, Any] | None,
        *,
        source_trust: str,
        source_ref: str,
    ) -> KnowledgeDecision:
        """阶段 2（validate）：确定性硬校验（枚举检查、垃圾降级、可信度越权拦截、目标存在性检查）。"""
        trust = source_trust if source_trust in VALID_TRUST_LEVELS else "low"
        if not isinstance(proposal, dict) or not proposal:
            return KnowledgeDecision(
                reason_tag="trivial_chat",
                action="ignore",
                category="general",
                title="",
                content="",
                source_trust=trust,
                source_ref=source_ref,
                rejected_reason="empty_or_malformed_proposal",
            )

        reason_tag = str(proposal.get("reason_tag") or "").strip()
        action = str(proposal.get("action") or "").strip()
        category = str(proposal.get("category") or "general").strip()
        title = str(proposal.get("title") or "").strip()[:80]
        content = str(proposal.get("content") or "").strip()
        raw_target = proposal.get("replace_target")
        replace_target = (
            str(raw_target).strip() if isinstance(raw_target, str) and raw_target.strip() else None
        )

        if reason_tag not in VALID_REASON_TAGS or action not in VALID_ACTIONS:
            return KnowledgeDecision(
                reason_tag="trivial_chat",
                action="ignore",
                category="general",
                title=title,
                content=content,
                source_trust=trust,
                source_ref=source_ref,
                rejected_reason="invalid_enum",
            )
        if category not in VALID_CATEGORIES:
            category = "general"

        # 规则 1：trivial_chat / already_covered 一律强制降级为 ignore
        if reason_tag in {"trivial_chat", "already_covered"} or action == "ignore":
            return KnowledgeDecision(
                reason_tag=reason_tag,
                action="ignore",
                category=category,
                title=title,
                content=content,
                source_trust=trust,
                source_ref=source_ref,
                replace_target=replace_target,
                rejected_reason="downgraded_to_ignore" if action != "ignore" else "",
            )

        if action == "create" and (not title or not content):
            return KnowledgeDecision(
                reason_tag=reason_tag,
                action="ignore",
                category=category,
                title=title,
                content=content,
                source_trust=trust,
                source_ref=source_ref,
                rejected_reason="missing_title_or_content",
            )

        if action in {"update", "deprecate"}:
            if not replace_target:
                return KnowledgeDecision(
                    reason_tag=reason_tag,
                    action="ignore",
                    category=category,
                    title=title,
                    content=content,
                    source_trust=trust,
                    source_ref=source_ref,
                    rejected_reason="missing_replace_target",
                )
            existing = self.get_note_by_id(replace_target)
            if existing is None:
                return KnowledgeDecision(
                    reason_tag=reason_tag,
                    action="ignore",
                    category=category,
                    title=title,
                    content=content,
                    source_trust=trust,
                    source_ref=source_ref,
                    replace_target=replace_target,
                    rejected_reason="replace_target_not_found",
                )
            # 规则 2：low 来源严禁覆盖或 deprecate high / shared_experience 条目
            if trust == "low" and existing.source_trust in {"high", "shared_experience"}:
                return KnowledgeDecision(
                    reason_tag=reason_tag,
                    action="ignore",
                    category=existing.category,
                    title=title,
                    content=content,
                    source_trust=trust,
                    source_ref=source_ref,
                    replace_target=replace_target,
                    rejected_reason="trust_violation",
                )

        return KnowledgeDecision(
            reason_tag=reason_tag,
            action=action,
            category=category,
            title=title,
            content=content,
            source_trust=trust,
            source_ref=source_ref,
            replace_target=replace_target,
        )

    def commit(
        self, decision: KnowledgeDecision, *, now_ts: int | None = None
    ) -> KnowledgeNote | None:
        """阶段 3（commit）：临时文件 + os.replace 原子写入，严禁物理删除旧文件。"""
        if decision.action == "ignore":
            return None

        ts = int(now_ts if now_ts is not None else time.time())
        iso_now = datetime.fromtimestamp(ts, tz=UTC).replace(microsecond=0).isoformat()

        if decision.action == "create":
            digest = hashlib.sha256(
                f"{decision.category}:{decision.title}:{ts}".encode()
            ).hexdigest()[:10]
            note_id = f"{decision.category}_{digest}"
            target_path = self.notes_dir / decision.category / f"{note_id}.md"
            md = _format_note_markdown(
                note_id=note_id,
                title=decision.title,
                category=decision.category,
                source_trust=decision.source_trust,
                source_ref=decision.source_ref,
                status="active",
                updated_at=iso_now,
                replace_target=None,
                content=decision.content,
            )
            _atomic_write_text(target_path, md)
            return _parse_note_file(target_path)

        existing = self.get_note_by_id(decision.replace_target or "")
        if existing is None:
            return None

        if decision.action == "update":
            kept_trust = (
                existing.source_trust
                if TRUST_RANK.get(existing.source_trust, 1)
                > TRUST_RANK.get(decision.source_trust, 1)
                else decision.source_trust
            )
            md = _format_note_markdown(
                note_id=existing.id,
                title=decision.title or existing.title,
                category=existing.category,
                source_trust=kept_trust,
                source_ref=decision.source_ref or existing.source_ref,
                status="active",
                updated_at=iso_now,
                replace_target=existing.id,
                content=decision.content or existing.content,
            )
            _atomic_write_text(existing.file_path, md)
            return _parse_note_file(existing.file_path)

        if decision.action == "deprecate":
            md = _format_note_markdown(
                note_id=existing.id,
                title=existing.title,
                category=existing.category,
                source_trust=existing.source_trust,
                source_ref=existing.source_ref,
                status="deprecated",
                updated_at=iso_now,
                replace_target=existing.id,
                content=existing.content,
            )
            _atomic_write_text(existing.file_path, md)
            return _parse_note_file(existing.file_path)

        return None

    async def process_candidate(
        self,
        *,
        raw_content: str,
        source_trust: str,
        source_ref: str,
        llm_caller: StructuredCaller,
        now_ts: int | None = None,
    ) -> tuple[KnowledgeDecision, KnowledgeNote | None]:
        """端到端执行 prepare -> validate -> commit 管线。"""
        proposal = await self.prepare(
            raw_content=raw_content,
            source_trust=source_trust,
            source_ref=source_ref,
            llm_caller=llm_caller,
        )
        decision = self.validate(proposal, source_trust=source_trust, source_ref=source_ref)
        saved = self.commit(decision, now_ts=now_ts)
        return decision, saved

    # === 轻量 zip 快照与回滚 ===

    def create_snapshot(
        self,
        label: str = "",
        *,
        max_snapshots: int = 10,
        max_total_bytes: int = 50 * 1024 * 1024,
        now_ts: int | None = None,
    ) -> SnapshotInfo:
        """打包 `knowledge/auto_learned/` 与 `Memory.db`（若存在）至 `snapshots/` 并执行轮转。"""
        ts = int(now_ts if now_ts is not None else time.time())
        clean_label = re.sub(r"[^A-Za-z0-9_-]", "", (label or "").strip())[:24]
        suffix = f"_{clean_label}" if clean_label else ""
        snap_id = f"snap_{ts}{suffix}"
        zip_path = self.snapshots_dir / f"{snap_id}.zip"
        counter = 1
        while zip_path.exists():
            snap_id = f"snap_{ts}{suffix}_{counter}"
            zip_path = self.snapshots_dir / f"{snap_id}.zip"
            counter += 1

        tmp_zip = self.snapshots_dir / f".{snap_id}.tmp.zip"
        try:
            with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                if self.notes_dir.is_dir():
                    for file_path in sorted(self.notes_dir.rglob("*")):
                        if file_path.is_file():
                            arcname = file_path.relative_to(self.instance_dir).as_posix()
                            zf.write(file_path, arcname=arcname)

                db_path = self.instance_dir / "memory.db"
                if db_path.is_file():
                    with tempfile.TemporaryDirectory() as td:
                        bak_db = Path(td) / "memory.db"
                        src_conn = sqlite3.connect(str(db_path))
                        try:
                            dst_conn = sqlite3.connect(str(bak_db))
                            try:
                                src_conn.backup(dst_conn)
                            finally:
                                dst_conn.close()
                        finally:
                            src_conn.close()
                        zf.write(bak_db, arcname="memory.db")
            os.replace(str(tmp_zip), str(zip_path))
        except Exception:
            try:
                tmp_zip.unlink()
            except OSError:
                pass
            raise

        self._rotate_snapshots(max_snapshots=max_snapshots, max_total_bytes=max_total_bytes)
        return SnapshotInfo(
            snapshot_id=snap_id,
            path=zip_path,
            size_bytes=zip_path.stat().st_size,
            created_at=ts,
        )

    def list_snapshots(self) -> list[SnapshotInfo]:
        if not self.snapshots_dir.is_dir():
            return []
        infos: list[SnapshotInfo] = []
        for zp in sorted(self.snapshots_dir.glob("*.zip")):
            st = zp.stat()
            infos.append(
                SnapshotInfo(
                    snapshot_id=zp.stem,
                    path=zp,
                    size_bytes=int(st.st_size),
                    created_at=int(st.st_mtime),
                )
            )
        infos.sort(key=lambda item: (item.snapshot_id, item.created_at))
        return infos

    def _rotate_snapshots(self, *, max_snapshots: int, max_total_bytes: int) -> None:
        snaps = self.list_snapshots()
        while len(snaps) > max(1, int(max_snapshots)):
            oldest = snaps.pop(0)
            try:
                oldest.path.unlink()
            except OSError:
                pass

        total_bytes = sum(s.size_bytes for s in snaps)
        while len(snaps) > 1 and total_bytes > max(1024, int(max_total_bytes)):
            oldest = snaps.pop(0)
            total_bytes -= oldest.size_bytes
            try:
                oldest.path.unlink()
            except OSError:
                pass

    def restore_snapshot(self, snapshot_id: str) -> bool:
        """从指定快照恢复 `knowledge/auto_learned/` 与 `Memory.db`（绝不触碰 `id_snapshot.md`）。"""
        zip_path = self.snapshots_dir / f"{snapshot_id}.zip"
        if not zip_path.is_file():
            return False

        # 先清空当前 auto_learned 目录以保证精确回滚
        if self.notes_dir.is_dir():
            shutil.rmtree(self.notes_dir)
        self.notes_dir.mkdir(parents=True, exist_ok=True)

        base_resolved = self.instance_dir.resolve()
        with zipfile.ZipFile(zip_path, "r") as zf:
            for member in zf.infolist():
                if member.is_dir():
                    continue
                rel = Path(member.filename)
                # 严禁路径穿越，严禁覆盖只读封存快照 id_snapshot.md
                if rel.is_absolute() or ".." in rel.parts or rel.name == "id_snapshot.md":
                    continue
                target = (self.instance_dir / rel).resolve()
                if not str(target).startswith(str(base_resolved)):
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                data = zf.read(member.filename)
                fd, tmp_name = tempfile.mkstemp(prefix=".restore_", dir=str(target.parent))
                tmp_path = Path(tmp_name)
                try:
                    with os.fdopen(fd, "wb") as fp:
                        fp.write(data)
                    os.replace(str(tmp_path), str(target))
                except Exception:
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass
                    raise
        return True
