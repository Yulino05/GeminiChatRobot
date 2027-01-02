"""表情包 OCR 配文侧车缓存（`runtime/cache/sticker_ocr_index.json`）。"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import tempfile
import threading
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# 支持自动扫描入库的本地表情包图片文件扩展名集合
STICKER_EXTENSIONS: set[str] = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
# 表情包 OCR 配文侧车缓存 schema 版本号
STICKER_OCR_CACHE_SCHEMA_VERSION: int = 1
_STICKER_SHA256_CHUNK_BYTES: int = 65536
_STICKER_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def normalize_sticker_rel_path(rel_path: str | Path) -> str:
    return str(rel_path).replace("\\", "/").strip().lstrip("/")


def _compute_sticker_sha256(file_path: Path) -> str | None:
    try:
        hasher = hashlib.sha256()
        with file_path.open("rb") as handle:
            while True:
                chunk = handle.read(_STICKER_SHA256_CHUNK_BYTES)
                if not chunk:
                    break
                hasher.update(chunk)
        return hasher.hexdigest()
    except OSError:
        return None


def _iter_sticker_image_files(stickers_dir: Path) -> list[Path]:
    """按 StickerManager 相同扫描规则只读枚举表情包图片文件（绝不修改原图）。"""
    if not stickers_dir.is_dir():
        return []
    files: list[Path] = []
    for entry in sorted(stickers_dir.iterdir()):
        if entry.name.startswith("."):
            continue
        if entry.is_dir():
            for child in sorted(entry.iterdir()):
                if child.is_file() and child.suffix.lower() in STICKER_EXTENSIONS:
                    files.append(child)
        elif entry.is_file() and entry.suffix.lower() in STICKER_EXTENSIONS:
            files.append(entry)
    return files


@dataclass(frozen=True)
class StickerOcrEntry:
    """单张表情包的只读 OCR 配文侧车记录。"""

    rel_path: str
    sha256: str
    text: str
    confidence: float
    updated_at: int


@dataclass(frozen=True)
class StickerScanTarget:
    """待增量提取 OCR 配文的表情包文件目标。"""

    rel_path: str
    file_path: Path
    sha256: str


class StickerOcrCache:
    """表情包 OCR 配文侧车缓存（`runtime/cache/sticker_ocr_index.json`）。

    特性：
    - 仅以相对 POSIX 路径 + 文件 SHA-256 增量索引，绝不修改 `stickers/` 原始图片；
    - 进程内 `threading.Lock` 串行写保护 + `NamedTemporaryFile + flush + fsync + os.replace` 原子写盘；
    - 磁盘文件缺失、损坏或 schema 异常时静默重置为空表，绝不阻塞主对话。
    """

    def __init__(self, cache_path: Path | str) -> None:
        self.cache_path = Path(cache_path)
        self._lock = threading.Lock()
        self._ocr_model_version: str = ""
        self._items: dict[str, StickerOcrEntry] = {}
        self._loaded: bool = False

    @property
    def ocr_model_version(self) -> str:
        with self._lock:
            self._ensure_loaded_locked()
            return self._ocr_model_version

    def _reset_empty_locked(self) -> None:
        self._ocr_model_version = ""
        self._items = {}
        self._loaded = True

    def _ensure_loaded_locked(self) -> None:
        if not self._loaded:
            self._load_locked()

    def _load_locked(self) -> None:
        if not self.cache_path.is_file():
            self._reset_empty_locked()
            return
        try:
            raw_text = self.cache_path.read_text(encoding="utf-8")
            payload = json.loads(raw_text)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
            self._reset_empty_locked()
            return

        if not isinstance(payload, dict):
            self._reset_empty_locked()
            return
        schema_ver = payload.get("schema_version")
        if isinstance(schema_ver, bool) or schema_ver != STICKER_OCR_CACHE_SCHEMA_VERSION:
            self._reset_empty_locked()
            return
        raw_items = payload.get("items")
        if not isinstance(raw_items, dict):
            self._reset_empty_locked()
            return

        raw_model_ver = payload.get("ocr_model_version", "")
        model_ver = raw_model_ver if isinstance(raw_model_ver, str) else ""

        parsed: dict[str, StickerOcrEntry] = {}
        for raw_key, raw_val in raw_items.items():
            if not isinstance(raw_key, str) or not isinstance(raw_val, dict):
                continue
            rel_path = normalize_sticker_rel_path(raw_key)
            if not rel_path:
                continue
            raw_sha = raw_val.get("sha256")
            raw_txt = raw_val.get("text")
            raw_conf = raw_val.get("confidence", 0.0)
            raw_ts = raw_val.get("updated_at", 0)
            if not isinstance(raw_sha, str) or not _STICKER_SHA256_RE.fullmatch(raw_sha.lower()):
                continue
            if not isinstance(raw_txt, str):
                continue
            if isinstance(raw_conf, bool) or isinstance(raw_ts, bool):
                continue
            try:
                conf = float(raw_conf)
                updated_at = int(raw_ts)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(conf):
                continue
            parsed[rel_path] = StickerOcrEntry(
                rel_path=rel_path,
                sha256=raw_sha.lower(),
                text=raw_txt.strip(),
                confidence=max(0.0, min(1.0, conf)),
                updated_at=max(0, updated_at),
            )

        self._ocr_model_version = model_ver
        self._items = parsed
        self._loaded = True

    def _save_payload_locked(
        self,
        items: Mapping[str, StickerOcrEntry],
        ocr_model_version: str,
    ) -> None:
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": STICKER_OCR_CACHE_SCHEMA_VERSION,
            "ocr_model_version": ocr_model_version,
            "items": {
                rel_path: {
                    "sha256": entry.sha256,
                    "text": entry.text,
                    "confidence": entry.confidence,
                    "updated_at": entry.updated_at,
                }
                for rel_path, entry in sorted(items.items())
            },
        }
        serialized = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False) + "\n"
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.cache_path.parent,
                prefix=f".{self.cache_path.name}.",
                suffix=".tmp",
                delete=False,
            ) as tmp_file:
                tmp_path = Path(tmp_file.name)
                tmp_file.write(serialized)
                tmp_file.flush()
                os.fsync(tmp_file.fileno())
            os.replace(tmp_path, self.cache_path)
            tmp_path = None
        finally:
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def reload(self) -> None:
        """强制从磁盘重新加载侧车缓存（损坏时静默重置为空表）。"""
        with self._lock:
            self._load_locked()

    def get_entry(
        self,
        rel_path: str,
        *,
        sha256: str | None = None,
    ) -> StickerOcrEntry | None:
        key = normalize_sticker_rel_path(rel_path)
        if not key:
            return None
        with self._lock:
            self._ensure_loaded_locked()
            entry = self._items.get(key)
        if entry is None:
            return None
        if sha256 is not None and entry.sha256 != str(sha256).lower():
            return None
        return entry

    def get_text(self, rel_path: str, *, sha256: str | None = None) -> str:
        """读取单张表情包的缓存配文；未命中或哈希不一致返回空串。"""
        entry = self.get_entry(rel_path, sha256=sha256)
        return entry.text if entry is not None else ""

    def get_all_texts(self) -> dict[str, str]:
        """返回所有带非空配文的 `{rel_posix_path: text}` 快照字典。"""
        with self._lock:
            self._ensure_loaded_locked()
            return {k: v.text for k, v in self._items.items() if v.text}

    def get_all_entries(self) -> dict[str, StickerOcrEntry]:
        """返回全部侧车缓存条目的只读快照字典。"""
        with self._lock:
            self._ensure_loaded_locked()
            return dict(self._items)

    def list_stale_or_missing(
        self,
        stickers_dir: Path | str,
        *,
        max_items: int = 10,
        ocr_model_version: str | None = None,
    ) -> list[StickerScanTarget]:
        """只读扫描表情包目录，返回最多 `max_items` 个新增、内容变化或模型版本过期的文件。"""
        budget = max(0, int(max_items))
        if budget == 0:
            return []
        root = Path(stickers_dir)
        files = _iter_sticker_image_files(root)
        if not files:
            return []

        with self._lock:
            self._ensure_loaded_locked()
            snapshot = dict(self._items)
            cached_model_ver = self._ocr_model_version

        force_refresh = bool(
            ocr_model_version is not None and ocr_model_version != cached_model_ver
        )
        targets: list[StickerScanTarget] = []
        for file_path in files:
            if len(targets) >= budget:
                break
            rel_path = normalize_sticker_rel_path(file_path.relative_to(root).as_posix())
            sha256 = _compute_sticker_sha256(file_path)
            if sha256 is None:
                continue
            existing = snapshot.get(rel_path)
            if force_refresh or existing is None or existing.sha256 != sha256:
                targets.append(
                    StickerScanTarget(
                        rel_path=rel_path,
                        file_path=file_path,
                        sha256=sha256,
                    )
                )
        return targets

    def upsert_entries(
        self,
        entries: Sequence[StickerOcrEntry] | Mapping[str, Mapping[str, Any]],
        *,
        ocr_model_version: str | None = None,
    ) -> int:
        """批量增量写入表情包 OCR 条目并原子落盘，返回成功写入条数。"""
        now_ts = int(time.time())
        normalized_entries: list[StickerOcrEntry] = []

        if isinstance(entries, Mapping):
            for raw_rel, meta in entries.items():
                if not isinstance(meta, Mapping):
                    continue
                rel_path = normalize_sticker_rel_path(raw_rel)
                raw_sha = str(meta.get("sha256", "")).strip().lower()
                if not rel_path or not _STICKER_SHA256_RE.fullmatch(raw_sha):
                    continue
                text = str(meta.get("text", "")).strip()
                raw_conf = meta.get("confidence", 0.0)
                raw_ts = meta.get("updated_at", now_ts)
                if isinstance(raw_conf, bool) or isinstance(raw_ts, bool):
                    continue
                try:
                    conf = float(raw_conf)
                    ts_val = int(raw_ts)
                except (TypeError, ValueError):
                    continue
                if not math.isfinite(conf):
                    continue
                normalized_entries.append(
                    StickerOcrEntry(
                        rel_path=rel_path,
                        sha256=raw_sha,
                        text=text,
                        confidence=max(0.0, min(1.0, conf)),
                        updated_at=max(0, ts_val),
                    )
                )
        else:
            for item in entries:
                rel_path = normalize_sticker_rel_path(item.rel_path)
                raw_sha = str(item.sha256).strip().lower()
                if not rel_path or not _STICKER_SHA256_RE.fullmatch(raw_sha):
                    continue
                conf = float(item.confidence)
                if not math.isfinite(conf):
                    continue
                normalized_entries.append(
                    StickerOcrEntry(
                        rel_path=rel_path,
                        sha256=raw_sha,
                        text=str(item.text).strip(),
                        confidence=max(0.0, min(1.0, conf)),
                        updated_at=max(0, int(item.updated_at)),
                    )
                )

        with self._lock:
            self._ensure_loaded_locked()
            next_version = (
                str(ocr_model_version) if ocr_model_version is not None else self._ocr_model_version
            )
            version_changed = next_version != self._ocr_model_version
            # 若 OCR 模型版本切换（含从空版本切换为指定版本），重置旧版本条目以便后续增量批次完整刷新
            if ocr_model_version is not None and next_version != self._ocr_model_version:
                next_items: dict[str, StickerOcrEntry] = {}
            else:
                next_items = dict(self._items)
            for entry in normalized_entries:
                next_items[entry.rel_path] = entry
            if normalized_entries or version_changed or not self.cache_path.is_file():
                self._save_payload_locked(next_items, next_version)
            self._items = next_items
            self._ocr_model_version = next_version
            return len(normalized_entries)

    def prune_missing(self, existing_rel_paths: Iterable[str]) -> int:
        """移除已从表情包目录删除的条目并原子落盘，返回清理条数。"""
        keep = {
            normalize_sticker_rel_path(path)
            for path in existing_rel_paths
            if normalize_sticker_rel_path(path)
        }
        with self._lock:
            self._ensure_loaded_locked()
            stale_keys = [key for key in self._items if key not in keep]
            if not stale_keys:
                return 0
            next_items = {k: v for k, v in self._items.items() if k in keep}
            self._save_payload_locked(next_items, self._ocr_model_version)
            self._items = next_items
            return len(stale_keys)
