"""本地内容资产管理：表情包目录扫描、二次元口癖池与热梗/黑话词典。"""

from __future__ import annotations

import hashlib
import json
import math
import os
import random
import re
import tempfile
import threading
import time
from collections import deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from core.identifiers import SessionId, normalize_session_id
from core.perception.similarity import cosine_similarity, l2_normalize, top_k_similar


@dataclass(frozen=True)
class PersonaLoreEntry:
    keywords: tuple[str, ...]
    time_window: tuple[int, int] | None
    content: str


def in_time_window(hour: int, window: tuple[int, int]) -> bool:
    start, end = window
    if start <= end:
        return start <= hour < end
    return hour >= start or hour < end


class PersonaLoreManager:
    """按 mtime 热加载人设彩蛋词典，未命中时保持 0 字符注入。"""

    def __init__(self, file_path: Path | str) -> None:
        self.file_path = Path(file_path)
        self._cached_sig: tuple[int, int] | None = None
        self._cached_entries: list[PersonaLoreEntry] = []

    def _signature(self) -> tuple[int, int] | None:
        try:
            stat = self.file_path.stat()
            return stat.st_mtime_ns, stat.st_size
        except OSError:
            return None

    def load_entries(self) -> list[PersonaLoreEntry]:
        sig = self._signature()
        if sig is None:
            self._cached_sig, self._cached_entries = None, []
            return []
        if sig == self._cached_sig:
            return list(self._cached_entries)
        try:
            lines = self.file_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        entries: list[PersonaLoreEntry] = []
        for raw in lines:
            line = raw.strip()
            if not line or line.startswith("#") or "|" not in line:
                continue
            left, content = (part.strip() for part in line.split("|", 1))
            if not content:
                continue
            keywords: list[str] = []
            time_window: tuple[int, int] | None = None
            for token in re.split(r"[,，、]", left):
                token = token.strip()
                match = re.fullmatch(r"\[TIME:(\d{1,2})-(\d{1,2})\]", token, re.IGNORECASE)
                if match:
                    start, end = int(match.group(1)), int(match.group(2))
                    if start < 24 and end < 24:
                        time_window = (start, end)
                    continue
                if token:
                    keywords.append(token.lower())
            entries.append(PersonaLoreEntry(tuple(keywords), time_window, content))
        self._cached_sig, self._cached_entries = sig, entries
        return list(entries)

    def match(
        self,
        trigger_text: str,
        recent_user_texts: Sequence[str],
        *,
        now_hour: int,
        max_items: int = 2,
    ) -> list[str]:
        current = (trigger_text or "").lower()
        history = [(text or "").lower() for text in recent_user_texts]
        current_hits: list[str] = []
        history_hits: list[str] = []
        for entry in self.load_entries():
            if entry.time_window is not None and not in_time_window(now_hour, entry.time_window):
                continue
            if not entry.keywords:
                continue
            current_match = any(keyword in current for keyword in entry.keywords)
            history_match = any(
                any(keyword in text for keyword in entry.keywords) for text in history
            )
            if current_match:
                current_hits.append(entry.content)
            elif history_match:
                history_hits.append(entry.content)
        return (current_hits + history_hits)[: max(0, int(max_items))]

    def match_with_embeddings(
        self,
        trigger_text: str,
        recent_user_texts: Sequence[str],
        *,
        now_hour: int,
        max_items: int = 2,
        query_embedding: Sequence[float] | None = None,
        entry_embeddings: (
            Sequence[Sequence[float] | None] | Mapping[str, Sequence[float] | None] | None
        ) = None,
        min_score: float = 0.72,
    ) -> list[str]:
        """纯计算增强匹配：精确关键词命中最高优先，名额未满时对时间窗内条目做语义补足。"""
        limit = max(0, int(max_items))
        if limit == 0:
            return []

        entries = self.load_entries()
        current = (trigger_text or "").lower()
        history = [(text or "").lower() for text in recent_user_texts]
        current_hits: list[str] = []
        history_hits: list[str] = []
        for entry in entries:
            if entry.time_window is not None and not in_time_window(now_hour, entry.time_window):
                continue
            if not entry.keywords:
                continue
            current_match = any(keyword in current for keyword in entry.keywords)
            history_match = any(
                any(keyword in text for keyword in entry.keywords) for text in history
            )
            if current_match:
                current_hits.append(entry.content)
            elif history_match:
                history_hits.append(entry.content)

        results: list[str] = (current_hits + history_hits)[:limit]
        if len(results) >= limit or query_embedding is None or entry_embeddings is None:
            return results

        seen_contents: set[str] = set(results)
        semantic_candidates: list[tuple[str, Sequence[float]]] = []
        for idx, entry in enumerate(entries):
            if entry.time_window is not None and not in_time_window(now_hour, entry.time_window):
                continue
            if entry.content in seen_contents:
                continue
            if isinstance(entry_embeddings, Mapping):
                cand_vec = entry_embeddings.get(entry.content)
            else:
                cand_vec = entry_embeddings[idx] if idx < len(entry_embeddings) else None
            if cand_vec is None:
                continue
            semantic_candidates.append((entry.content, cand_vec))

        if not semantic_candidates:
            return results

        semantic_hits = top_k_similar(
            query_embedding,
            semantic_candidates,
            top_k=len(semantic_candidates),
            min_score=float(min_score),
        )
        for hit in semantic_hits:
            if hit.item in seen_contents:
                continue
            results.append(hit.item)
            seen_contents.add(hit.item)
            if len(results) >= limit:
                break
        return results


def match_persona_lore(
    trigger_text: str,
    recent_user_texts: list[str],
    entries: list[PersonaLoreEntry],
    now_hour: int,
    max_items: int = 2,
) -> list[str]:
    """纯函数版本，供离线测试和调用方使用。"""
    current = (trigger_text or "").lower()
    history = [(text or "").lower() for text in recent_user_texts]
    current_hits: list[str] = []
    history_hits: list[str] = []
    for entry in entries:
        if entry.time_window is not None and not in_time_window(now_hour, entry.time_window):
            continue
        if not entry.keywords:
            continue
        if any(k in current for k in entry.keywords):
            current_hits.append(entry.content)
        elif any(any(k in text for k in entry.keywords) for text in history):
            history_hits.append(entry.content)
    return (current_hits + history_hits)[: max(0, int(max_items))]


# 支持自动扫描入库的本地表情包图片文件扩展名集合
_STICKER_EXTENSIONS: set[str] = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
# 提取回复末尾表情包标签的正则（兼容 [sticker:xxx]、[表情:xxx]、[发了表情包:xxx]、裸 [表情包] 及可选反引号包裹）
_STICKER_TAG_RE = re.compile(
    r"`*\[(?:sticker|发了表情包|发送表情包|表情包|发表情|表情)(?:[:：]\s*([^\]\s]+))?\s*\]`*",
    re.IGNORECASE,
)
# 带 low_ 前缀表情包的相对抽图权重（普通图为 1.0）
_LOW_WEIGHT_STICKER_WEIGHT: float = 0.25
# 情绪味道对表情包桶排序的乘法偏置上下界（只做有界轻偏置，绝不归零强绑死）
_AFFECT_BUCKET_BIAS_MIN: float = 0.20
_AFFECT_BUCKET_BIAS_MAX: float = 1.50
# 下划线前缀规则触发桶的 0 Token 关键词映射（仅命中场景时动态加入本轮候选，日常不占 Prompt）
_RULE_BUCKET_KEYWORDS: dict[str, tuple[str, ...]] = {
    "_困了晚安": (
        "晚安",
        "睡了",
        "去睡",
        "睡觉",
        "好困",
        "困死",
        "犯困",
        "熬夜",
        "打哈欠",
        "眯一会",
        "早点睡",
    ),
    "_冷热体感": (
        "好热",
        "热死",
        "热化",
        "中暑",
        "空调",
        "好冷",
        "冷死",
        "冻死",
        "发抖",
        "降温",
        "下雪",
        "秋裤",
        "天气",
    ),
    "_特殊场景": (
        "红包",
        "发财",
        "暴富",
        "老板大气",
        "收到",
        "遵命",
        "收到啦",
        "许愿",
        "保佑",
        "玄学",
        "出金",
        "欧皇",
        "抽卡",
    ),
}
# 各情绪桶给模型看的精简释义（按本轮可用子集动态渲染，避免与冷却过滤冲突）
_STICKER_BUCKET_DESCRIPTIONS: dict[str, str] = {
    "开心": "乐天大笑、摇尾巴、元气打招呼",
    "贴贴": "顺毛呼噜、撒娇比心、被哄和好",
    "夸夸": "星星眼崇拜、大力赞同、庆祝",
    "调皮": "精力过剩、拆家整活、得意吐舌",
    "心虚": "摸鱼装样子被抓、拆家装乖、尴尬开溜",
    "傲娇": "小小吃醋、嘴硬轻哼、害羞脸红",
    "炸毛": "红温哈气、被喊绰号、摸太重生气、和Grok掐架",
    "无语": "嫌弃吐槽、翻白眼、拒绝",
    "委屈": "挨批蔫了、鱼干见底、趴猫窝求哄",
    "宕机": "犯傻卡壳、精力耗尽摊平、听晕摆烂",
    "震惊": "闯祸吓一跳、大脑爆炸、目瞪口呆",
    "疑惑": "歪头不解、怀疑不信、认真琢磨",
    "吃瓜": "暗中观察、好奇凑热闹",
    "求投喂": "馋小鱼干、摇空罐子求投喂",
    "_困了晚安": "道晚安、犯困打哈欠、深夜催睡",
    "_冷热体感": "喊热化了、冷到发抖、聊天气体感",
    "_特殊场景": "财迷求红包、收到遵命、玄学许愿",
}


def _extract_flat_sticker_label(file_path: Path) -> tuple[str, list[str]]:
    """从表情包文件名提取主标签和匹配别名（兼容可选 `low_` 降权前缀）。

    例如 `01_元气招手_😄.png` 或 `low_65_遇见讨厌.png` -> 主标签与编号/名称/emoji 别名。
    """
    stem = file_path.stem.strip()
    clean_stem = stem[4:] if stem.lower().startswith("low_") else stem
    parts = [p.strip() for p in clean_stem.split("_") if p.strip()]
    aliases: list[str] = [stem, clean_stem, file_path.name]

    if len(parts) >= 2 and parts[0].isdigit():
        label = parts[1]
        aliases.append(label)
        aliases.append(parts[0])
        aliases.append(str(int(parts[0])))
        if len(parts) >= 3:
            aliases.append(parts[2])
    else:
        label = clean_stem

    return label, aliases


# 表情包 OCR 配文侧车缓存 schema 版本号
STICKER_OCR_CACHE_SCHEMA_VERSION: int = 1
_STICKER_SHA256_CHUNK_BYTES: int = 65536
_STICKER_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _normalize_sticker_rel_path(rel_path: str | Path) -> str:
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
                if child.is_file() and child.suffix.lower() in _STICKER_EXTENSIONS:
                    files.append(child)
        elif entry.is_file() and entry.suffix.lower() in _STICKER_EXTENSIONS:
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
            rel_path = _normalize_sticker_rel_path(raw_key)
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
        key = _normalize_sticker_rel_path(rel_path)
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
            rel_path = _normalize_sticker_rel_path(file_path.relative_to(root).as_posix())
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
                rel_path = _normalize_sticker_rel_path(raw_rel)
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
                rel_path = _normalize_sticker_rel_path(item.rel_path)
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
            _normalize_sticker_rel_path(path)
            for path in existing_rel_paths
            if _normalize_sticker_rel_path(path)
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


class StickerManager:
    """动态扫描表情包目录（支持子目录归桶、`_` 前缀规则触发桶、`low_` 前缀降权及平铺命名兼容）。

    内置按会话的近期冷却与候选列表随机打乱机制，显著提高全套表情包覆盖率。
    """

    def __init__(self, stickers_dir: Path | str, recent_cooldown: int = 3) -> None:
        self.stickers_dir = Path(stickers_dir)
        self.recent_cooldown = max(0, recent_cooldown)
        self._last_picked: dict[str, Path] = {}
        self._recent_labels: dict[SessionId, deque[str]] = {}

    def _scan_all(self) -> tuple[dict[str, list[Path]], dict[str, str], dict[str, Path]]:
        """返回 (主标签 -> 图片列表, 别名 -> 主标签, 单图精确别名 -> 对应文件路径)。"""
        categories: dict[str, list[Path]] = {}
        alias_to_label: dict[str, str] = {}
        direct_file_aliases: dict[str, Path] = {}
        if not self.stickers_dir.is_dir():
            return categories, alias_to_label, direct_file_aliases

        for entry in sorted(self.stickers_dir.iterdir()):
            if entry.name.startswith("."):
                continue
            if entry.is_dir():
                files = [
                    f
                    for f in sorted(entry.iterdir())
                    if f.is_file() and f.suffix.lower() in _STICKER_EXTENSIONS
                ]
                if files:
                    label = entry.name
                    categories.setdefault(label, []).extend(files)
                    alias_to_label[label] = label
                    if label.startswith("_") and len(label) > 1:
                        alias_to_label.setdefault(label[1:], label)
                    for f in files:
                        sub_label, sub_aliases = _extract_flat_sticker_label(f)
                        alias_to_label.setdefault(sub_label, label)
                        direct_file_aliases.setdefault(sub_label, f)
                        for alias in sub_aliases:
                            alias_to_label.setdefault(alias, label)
                            direct_file_aliases.setdefault(alias, f)
            elif entry.is_file() and entry.suffix.lower() in _STICKER_EXTENSIONS:
                label, aliases = _extract_flat_sticker_label(entry)
                categories.setdefault(label, []).append(entry)
                alias_to_label[label] = label
                direct_file_aliases.setdefault(label, entry)
                for alias in aliases:
                    alias_to_label.setdefault(alias, label)
                    direct_file_aliases.setdefault(alias, entry)

        return categories, alias_to_label, direct_file_aliases

    def scan_catalog(self) -> tuple[dict[str, list[Path]], dict[str, str]]:
        """返回 (主标签 -> 图片路径列表, 别名 -> 主标签)。"""
        categories, alias_to_label, _ = self._scan_all()
        return categories, alias_to_label

    def list_available_categories(self, *, include_rule_buckets: bool = False) -> list[str]:
        """返回可用表情包标签列表；默认排除 `_` 前缀的规则触发桶以精简日常 Prompt。"""
        categories, _ = self.scan_catalog()
        if include_rule_buckets:
            return list(categories.keys())
        return [label for label in categories.keys() if not label.startswith("_")]

    def count_stickers(self) -> tuple[int, int, int]:
        """返回 `(总图片数, 日常桶数, 规则桶数)`，供 `/详细状态` 准确展示库存。"""
        categories, _ = self.scan_catalog()
        total_images = sum(len(files) for files in categories.values())
        daily_buckets = sum(1 for lbl in categories if not lbl.startswith("_"))
        rule_buckets = sum(1 for lbl in categories if lbl.startswith("_"))
        return total_images, daily_buckets, rule_buckets

    @staticmethod
    def format_candidates_for_prompt(categories: Sequence[str]) -> str:
        """按本轮实际可用桶动态渲染带释义清单，避免与冷却子集矛盾。"""
        lines: list[str] = []
        for label in categories:
            desc = _STICKER_BUCKET_DESCRIPTIONS.get(label, "")
            if desc:
                lines.append(f"- {label}：{desc}")
            else:
                lines.append(f"- {label}")
        return "\n".join(lines)

    def match_rule_bucket_labels(self, text: str) -> list[str]:
        """0 Token 按当前语境匹配 `_` 前缀规则触发桶，仅命中时返回对应桶标签。"""
        clean = (text or "").strip()
        if not clean:
            return []
        categories, _ = self.scan_catalog()
        matched: list[str] = []
        for bucket_name, keywords in _RULE_BUCKET_KEYWORDS.items():
            if bucket_name in categories and any(kw in clean for kw in keywords):
                matched.append(bucket_name)
        return matched

    def get_shuffled_candidates(self, session_id: SessionId | int) -> list[str]:
        """返回打乱顺序且排除了本会话最近刚用过标签的日常候选列表。"""
        sid = normalize_session_id(session_id)
        all_labels = self.list_available_categories(include_rule_buckets=False)
        if not all_labels:
            return []
        recent = set(self._recent_labels.get(sid, ()))
        candidates = [label for label in all_labels if label not in recent]
        if not candidates:
            candidates = list(all_labels)
        random.shuffle(candidates)
        return candidates

    def mark_used(self, session_id: SessionId | int, label: str) -> None:
        """记录某会话刚刚发过的表情包标签，近期内避免重复选中。"""
        if self.recent_cooldown <= 0 or not label:
            return
        sid = normalize_session_id(session_id)
        history = self._recent_labels.get(sid)
        if history is None:
            history = deque(maxlen=self.recent_cooldown)
            self._recent_labels[sid] = history
        history.append(label)

    def resolve_label(self, raw_label: str) -> str | None:
        """将模型输出的标签（支持主标签、编号、完整文件名或 emoji）解析为标准主标签。"""
        _, alias_to_label = self.scan_catalog()
        key = raw_label.strip()
        if key in alias_to_label:
            return alias_to_label[key]
        for _alias, label in alias_to_label.items():
            if label and label in key:
                return label
        return None

    @staticmethod
    def _weighted_pick(candidates: list[Path]) -> Path:
        weights = [
            _LOW_WEIGHT_STICKER_WEIGHT if f.stem.lower().startswith("low_") else 1.0
            for f in candidates
        ]
        return random.choices(candidates, weights=weights, k=1)[0]

    @staticmethod
    def rank_candidates_semantically(
        candidates: Sequence[str],
        *,
        query_embedding: Sequence[float] | None = None,
        bucket_embeddings: Mapping[str, Sequence[float]] | None = None,
    ) -> list[str]:
        """纯同步内存余弦重排候选表情包桶（保留全部候选，无向量时原样返回）。"""
        candidate_list = list(candidates)
        if not candidate_list or query_embedding is None or not bucket_embeddings:
            return candidate_list
        query_unit = l2_normalize(query_embedding)
        if query_unit is None:
            return candidate_list

        q_dim = len(query_unit)
        scored: list[tuple[int, float, int, str]] = []
        valid_count = 0
        for idx, label in enumerate(candidate_list):
            raw_vec = bucket_embeddings.get(label)
            cand_unit = l2_normalize(raw_vec) if raw_vec is not None else None
            if cand_unit is not None and len(cand_unit) == q_dim:
                cos = cosine_similarity(query_unit, cand_unit)
                scored.append((0, -cos, idx, label))
                valid_count += 1
            else:
                scored.append((1, 0.0, idx, label))

        if valid_count == 0:
            return candidate_list

        scored.sort(key=lambda item: (item[0], item[1], item[2]))
        return [item[3] for item in scored]

    @staticmethod
    def apply_affect_bucket_bias(
        candidates: Sequence[str],
        bucket_bias: Sequence[tuple[str, float]] = (),
    ) -> list[str]:
        """纯同步施加情绪味道有界乘法偏置（空偏置零变化，保留冷却、`low_` 降权与规则桶位置）。"""
        candidate_list = list(candidates)
        if not candidate_list or not bucket_bias:
            return candidate_list

        bias_map: dict[str, float] = {}
        for raw_label, raw_weight in bucket_bias:
            label = str(raw_label or "").strip()
            if not label or isinstance(raw_weight, bool):
                continue
            try:
                parsed = float(raw_weight)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(parsed):
                continue
            clamped = max(_AFFECT_BUCKET_BIAS_MIN, min(_AFFECT_BUCKET_BIAS_MAX, parsed))
            prev = bias_map.get(label, 1.0)
            bias_map[label] = max(
                _AFFECT_BUCKET_BIAS_MIN,
                min(_AFFECT_BUCKET_BIAS_MAX, prev * clamped),
            )

        if not bias_map:
            return candidate_list

        # 仅重排日常情绪桶，下划线规则触发桶原位保留，冷却排除的桶绝不重新加入
        daily_slots: list[int] = []
        daily_items: list[tuple[float, int, str]] = []
        for idx, label in enumerate(candidate_list):
            if label.startswith("_"):
                continue
            daily_slots.append(idx)
            weight = bias_map.get(label, 1.0)
            daily_items.append((-weight, idx, label))

        if len(daily_items) <= 1:
            return candidate_list

        daily_items.sort(key=lambda item: (item[0], item[1]))
        reordered = list(candidate_list)
        for slot_idx, (_, _, label) in zip(daily_slots, daily_items, strict=True):
            reordered[slot_idx] = label
        return reordered

    def _lookup_sticker_embedding(
        self,
        file_path: Path,
        sticker_embeddings: Mapping[str, Sequence[float]],
    ) -> Sequence[float] | None:
        try:
            rel_posix = _normalize_sticker_rel_path(
                file_path.relative_to(self.stickers_dir).as_posix()
            )
        except ValueError:
            rel_posix = ""
        if rel_posix and rel_posix in sticker_embeddings:
            return sticker_embeddings[rel_posix]
        if file_path.name in sticker_embeddings:
            return sticker_embeddings[file_path.name]
        raw_str = str(file_path)
        if raw_str in sticker_embeddings:
            return sticker_embeddings[raw_str]
        return None

    def _semantic_or_weighted_pick(
        self,
        candidates: list[Path],
        *,
        query_embedding: Sequence[float] | None = None,
        sticker_embeddings: Mapping[str, Sequence[float]] | None = None,
    ) -> Path:
        """纯同步桶内优选：有预计算向量时按余弦 × `low_` 0.25x 降权优选，否则回退随机抽图。"""
        if query_embedding is None or not sticker_embeddings:
            return self._weighted_pick(candidates)
        query_unit = l2_normalize(query_embedding)
        if query_unit is None:
            return self._weighted_pick(candidates)

        q_dim = len(query_unit)
        best_choice: Path | None = None
        best_score: float = -1.0
        for file_path in candidates:
            raw_vec = self._lookup_sticker_embedding(file_path, sticker_embeddings)
            if raw_vec is None:
                continue
            cand_unit = l2_normalize(raw_vec)
            if cand_unit is None or len(cand_unit) != q_dim:
                continue
            cos = cosine_similarity(query_unit, cand_unit)
            affinity = (cos + 1.0) * 0.5
            weight = (
                _LOW_WEIGHT_STICKER_WEIGHT if file_path.stem.lower().startswith("low_") else 1.0
            )
            score = affinity * weight
            if best_choice is None or score > best_score:
                best_choice = file_path
                best_score = score

        if best_choice is None:
            return self._weighted_pick(candidates)
        return best_choice

    def pick_sticker(
        self,
        category: str,
        *,
        query_embedding: Sequence[float] | None = None,
        sticker_embeddings: Mapping[str, Sequence[float]] | None = None,
    ) -> Path | None:
        categories, _, direct_file_aliases = self._scan_all()
        key = (category or "").strip()
        # 优先处理桶主标签抽图（支持预计算向量语义优选与 low_ 前缀 0.25x 降权）
        if key in categories:
            files = categories[key]
            if not files:
                return None
            if len(files) == 1:
                choice = files[0]
            else:
                last = self._last_picked.get(key)
                candidates = [f for f in files if f != last] or files
                choice = self._semantic_or_weighted_pick(
                    candidates,
                    query_embedding=query_embedding,
                    sticker_embeddings=sticker_embeddings,
                )
            self._last_picked[key] = choice
            return choice

        # 其次兼容按编号/具体表情名精确指定单张图（如动作工具指定 24 / 馋哭想吃 / 达咩拒绝）
        if key in direct_file_aliases:
            choice = direct_file_aliases[key]
            self._last_picked[key] = choice
            return choice

        resolved = self.resolve_label(key)
        if not resolved:
            return None
        resolved_files = categories.get(resolved)
        if not resolved_files:
            return None
        if len(resolved_files) == 1:
            choice = resolved_files[0]
        else:
            last = self._last_picked.get(resolved)
            candidates = [f for f in resolved_files if f != last] or resolved_files
            choice = self._semantic_or_weighted_pick(
                candidates,
                query_embedding=query_embedding,
                sticker_embeddings=sticker_embeddings,
            )
        self._last_picked[resolved] = choice
        return choice


def extract_sticker_tag(
    reply_text: str,
    valid_categories: Sequence[str],
    sticker_manager: StickerManager | None = None,
) -> tuple[str, str | None]:
    """从模型回复中提取并清理表情包标签（兼容 [表情:xxx] / [发了表情包:xxx] / [表情包]）。"""
    chosen: str | None = None
    valid_set = set(valid_categories)
    for match in _STICKER_TAG_RE.finditer(reply_text):
        raw_candidate = match.group(1)
        if not raw_candidate:
            continue
        candidate = raw_candidate.strip()
        if chosen is None and valid_set:
            if candidate in valid_set:
                chosen = candidate
            elif sticker_manager is not None:
                resolved = sticker_manager.resolve_label(candidate)
                if resolved in valid_set:
                    chosen = resolved
    clean_text = _STICKER_TAG_RE.sub("", reply_text).strip()
    return clean_text, chosen


@dataclass
class CatchphraseEntry:
    phrase: str
    context: str = ""

    def format_hint(self) -> str:
        if self.context:
            return f"「{self.phrase}」（适合：{self.context}）"
        return f"「{self.phrase}」"


class CatchphraseManager:
    """热读取 prompts/catchphrases.txt，按概率抽签并防连续复读，精准控制口癖触发频率。"""

    def __init__(self, file_path: Path | str, recent_cooldown: int = 5) -> None:
        self.file_path = Path(file_path)
        self.recent_cooldown = max(0, recent_cooldown)
        self._recent_by_session: dict[SessionId, deque[str]] = {}

    def load_entries(self) -> list[CatchphraseEntry]:
        if not self.file_path.is_file():
            return []
        entries: list[CatchphraseEntry] = []
        try:
            lines = self.file_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        for raw_line in lines:
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if "|" in line or "｜" in line:
                sep = "｜" if "｜" in line else "|"
                phrase, ctx = line.split(sep, 1)
                phrase, ctx = phrase.strip(), ctx.strip()
                if phrase:
                    entries.append(CatchphraseEntry(phrase=phrase, context=ctx))
            else:
                entries.append(CatchphraseEntry(phrase=line))
        return entries

    def roll_catchphrase(
        self, session_id: SessionId | int, probability: float
    ) -> CatchphraseEntry | None:
        if probability <= 0:
            return None
        entries = self.load_entries()
        if not entries or random.random() >= probability:
            return None

        sid = normalize_session_id(session_id)
        recent = set(self._recent_by_session.get(sid, ()))
        candidates = [e for e in entries if e.phrase not in recent] or entries
        choice = random.choice(candidates)

        if self.recent_cooldown > 0:
            history = self._recent_by_session.get(sid)
            if history is None:
                history = deque(maxlen=self.recent_cooldown)
                self._recent_by_session[sid] = history
            history.append(choice.phrase)
        return choice


@dataclass
class MemeRule:
    keywords: list[str]
    meaning: str
    auto_trigger: bool = False


@dataclass
class MemeMatch:
    matched_keyword: str
    meaning: str
    auto_trigger: bool


_MEME_LATIN_OR_DIGIT_RE = re.compile(r"[a-z0-9]", re.IGNORECASE)


def _keyword_matches_text(keyword: str, text: str) -> bool:
    """匹配热梗关键词，避免拉丁短词和单字词被普通子串误撞。"""
    kw = str(keyword or "").strip().lower()
    raw_text = str(text or "")
    if not kw or not raw_text:
        return False

    # 一字关键词信息量不足，直接跳过。中文词保留至少三个字，降低日常短词误命中。
    compact_kw = re.sub(r"\s+", "", kw)
    if len(compact_kw) < (2 if _MEME_LATIN_OR_DIGIT_RE.search(compact_kw) else 3):
        return False

    if _MEME_LATIN_OR_DIGIT_RE.search(compact_kw):
        # 英文、数字梗需要词边界，30k 不应命中 130k 或 30kitty。
        return bool(
            re.search(
                rf"(?<![a-z0-9]){re.escape(compact_kw)}(?![a-z0-9])",
                raw_text.lower(),
                flags=re.IGNORECASE,
            )
        )

    # 中文没有空格边界，使用紧凑短语匹配。长度门槛已过滤低信息量单字词。
    compact_text = re.sub(r"\s+", "", raw_text.lower())
    return compact_kw in compact_text


class MemeManager:
    """热读取 prompts/memes.txt 并合并本群学到的梗，实现 0 Token 本地关键词命中与按需注入。"""

    def __init__(self, file_path: Path | str) -> None:
        self.file_path = Path(file_path)

    def load_global_rules(self) -> list[MemeRule]:
        if not self.file_path.is_file():
            return []
        try:
            lines = self.file_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []

        rules: list[MemeRule] = []
        for raw_line in lines:
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            normalized = line.replace("｜", "|")
            parts = [p.strip() for p in normalized.split("|")]
            if len(parts) < 2:
                continue
            kw_raw = parts[0].replace("，", ",").replace("、", ",")
            keywords = [k.strip() for k in kw_raw.split(",") if k.strip()]
            meaning = parts[1]
            if not keywords or not meaning:
                continue
            flag = parts[2].lower() if len(parts) >= 3 else ""
            auto_trigger = flag in {"触发", "自动触发", "trigger", "true", "1", "yes"}
            rules.append(MemeRule(keywords=keywords, meaning=meaning, auto_trigger=auto_trigger))
        return rules

    def match_text(
        self,
        text: str,
        session_memes: Sequence[Any] = (),
        max_hits: int = 6,
    ) -> tuple[list[MemeMatch], bool]:
        """检查文本命中了哪些热梗/黑话，返回 (命中列表, 是否应强制触发回复)。"""
        cleaned = text.strip()
        if not cleaned:
            return [], False

        rules: list[MemeRule] = []
        for sm in session_memes:
            kw_raw = str(getattr(sm, "keyword", "")).replace("，", ",").replace("、", ",")
            kws = [k.strip() for k in kw_raw.split(",") if k.strip()]
            meaning = str(getattr(sm, "meaning", "")).strip()
            if kws and meaning:
                rules.append(
                    MemeRule(
                        keywords=kws,
                        meaning=meaning,
                        auto_trigger=bool(getattr(sm, "auto_trigger", False)),
                    )
                )
        rules.extend(self.load_global_rules())

        hits: list[MemeMatch] = []
        seen_meanings: set[str] = set()
        should_trigger = False

        for rule in rules:
            matched_kw = ""
            for kw in rule.keywords:
                if _keyword_matches_text(kw, cleaned):
                    matched_kw = kw
                    break
            if not matched_kw:
                continue
            if rule.auto_trigger:
                should_trigger = True
            if rule.meaning not in seen_meanings:
                seen_meanings.add(rule.meaning)
                hits.append(
                    MemeMatch(
                        matched_keyword=matched_kw,
                        meaning=rule.meaning,
                        auto_trigger=rule.auto_trigger,
                    )
                )
            if len(hits) >= max_hits:
                break

        return hits, should_trigger

    @staticmethod
    def format_matches_for_prompt(matches: Sequence[MemeMatch]) -> str:
        if not matches:
            return ""
        return "\n".join(f"- 「{m.matched_keyword}」：{m.meaning}" for m in matches)


@dataclass(frozen=True)
class FoodEntry:
    """投喂食物词典条目。"""

    name: str
    aliases: tuple[str, ...]
    satiety_delta: float
    mood_delta: float
    reaction: str = ""
    matched_from_lexicon: bool = True


class FoodLexiconManager:
    """按 mtime 缓存并热加载 prompts/lexicon/foods.txt，支持别名匹配与未知食物默认兜底。"""

    DEFAULT_SATIETY_DELTA: float = 15.0
    DEFAULT_MOOD_DELTA: float = 1.0
    MAX_FOOD_NAME_CHARS: int = 24

    def __init__(self, file_path: Path | str) -> None:
        self.file_path = Path(file_path)
        self._cached_sig: tuple[int, int] | None = None
        self._cached_entries: list[FoodEntry] = []

    def _file_signature(self) -> tuple[int, int] | None:
        try:
            st = self.file_path.stat()
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def load_entries(self) -> list[FoodEntry]:
        sig = self._file_signature()
        if sig is None:
            self._cached_sig = None
            self._cached_entries = []
            return []
        if sig == self._cached_sig:
            return list(self._cached_entries)

        entries: list[FoodEntry] = []
        try:
            lines = self.file_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []

        for raw_line in lines:
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            parts = [p.strip() for p in line.replace("｜", "|").split("|")]
            if len(parts) < 3:
                continue
            raw_names = (
                parts[0].replace("／", "/").replace("，", "/").replace(",", "/").replace("、", "/")
            )
            aliases = tuple(n.strip() for n in raw_names.split("/") if n.strip())
            if not aliases:
                continue
            try:
                sat_delta = max(0.0, min(100.0, float(parts[1])))
                mood_delta = max(-10.0, min(10.0, float(parts[2])))
            except ValueError:
                continue
            reaction = parts[3].strip() if len(parts) >= 4 else ""
            entries.append(
                FoodEntry(
                    name=aliases[0][: self.MAX_FOOD_NAME_CHARS],
                    aliases=aliases,
                    satiety_delta=sat_delta,
                    mood_delta=mood_delta,
                    reaction=reaction,
                    matched_from_lexicon=True,
                )
            )

        self._cached_sig = sig
        self._cached_entries = entries
        return list(entries)

    def resolve_food(self, raw_food: str) -> FoodEntry:
        """按食物名/别名匹配词典；未命中时返回默认安全档位（+15 饱食度、+1 情绪）。"""
        cleaned = (raw_food or "").strip()
        if not cleaned:
            return FoodEntry(
                name="神秘小零食",
                aliases=("神秘小零食",),
                satiety_delta=self.DEFAULT_SATIETY_DELTA,
                mood_delta=self.DEFAULT_MOOD_DELTA,
                reaction="",
                matched_from_lexicon=False,
            )

        lowered = cleaned.lower()
        entries = self.load_entries()

        # 1. 精确命中主名或别名
        for entry in entries:
            for alias in entry.aliases:
                if alias.lower() == lowered:
                    return entry

        # 2. 子串命中（优先最长别名，避免“草莓蛋糕”被短词误抢）
        best_entry: FoodEntry | None = None
        best_len = 0
        for entry in entries:
            for alias in entry.aliases:
                al = alias.lower()
                if al and (al in lowered or lowered in al):
                    if len(al) > best_len:
                        best_len = len(al)
                        best_entry = entry
        if best_entry is not None:
            return best_entry

        safe_name = cleaned[: self.MAX_FOOD_NAME_CHARS]
        return FoodEntry(
            name=safe_name,
            aliases=(safe_name,),
            satiety_delta=self.DEFAULT_SATIETY_DELTA,
            mood_delta=self.DEFAULT_MOOD_DELTA,
            reaction="",
            matched_from_lexicon=False,
        )
