"""本地感知空闲 ONNX 卸载与表情包 OCR 侧车缓存低预算增量维护执行器。"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any

from core.assets import StickerManager, StickerOcrEntry

logger = logging.getLogger("muai.bili.scheduler")


async def run_local_perception_maintenance_tick(
    host: Any,
    *,
    now_mono: float | None = None,
    max_stickers: int = 10,
) -> dict[str, Any]:
    """后台低频本地感知维护：释放空闲 ONNX 会话并按低预算增量刷新表情包 OCR 侧车缓存。"""
    summary: dict[str, Any] = {
        "unloaded_plugins": (),
        "stickers_scanned": 0,
        "stickers_updated": 0,
        "stickers_pruned": 0,
    }
    local_perception = getattr(host, "local_perception", None)
    if local_perception is None:
        return summary

    try:
        unloaded = local_perception.unload_if_idle(now_mono=now_mono)
        summary["unloaded_plugins"] = tuple(unloaded) if unloaded else ()
    except Exception as exc:
        logger.warning("本地感知空闲卸载异常（已静默降级）: %s", type(exc).__name__)

    sticker_ocr_cache = getattr(host, "sticker_ocr_cache", None)
    if not getattr(local_perception, "ocr_enabled", False) or sticker_ocr_cache is None:
        return summary

    raw_stickers_dir = getattr(getattr(host, "cfg", None), "stickers_dir", None)
    if raw_stickers_dir is None:
        return summary
    stickers_dir = Path(raw_stickers_dir)

    try:
        ocr_plugin = getattr(local_perception, "ocr", None)
        ocr_model_ver = str(getattr(ocr_plugin, "model_version", "") or "")
        budget = max(0, int(max_stickers))
        targets = sticker_ocr_cache.list_stale_or_missing(
            stickers_dir,
            max_items=budget,
            ocr_model_version=(ocr_model_ver or None),
        )
        summary["stickers_scanned"] = len(targets)

        new_entries: list[StickerOcrEntry] = []
        now_ts = int(time.time())
        for target in targets:
            try:
                raw_bytes = target.file_path.read_bytes()
            except OSError:
                continue
            ocr_res = await local_perception.recognize_image(raw_bytes)
            if ocr_res is None:
                continue
            new_entries.append(
                StickerOcrEntry(
                    rel_path=target.rel_path,
                    sha256=target.sha256,
                    text=ocr_res.full_text,
                    confidence=ocr_res.avg_confidence,
                    updated_at=now_ts,
                )
            )

        refreshed_model_ver = str(getattr(ocr_plugin, "model_version", "") or ocr_model_ver)
        if new_entries:
            summary["stickers_updated"] = sticker_ocr_cache.upsert_entries(
                new_entries,
                ocr_model_version=(refreshed_model_ver or None),
            )

        if stickers_dir.is_dir():
            sticker_mgr = getattr(host, "stickers", None)
            if (
                not isinstance(sticker_mgr, StickerManager)
                or sticker_mgr.stickers_dir != stickers_dir
            ):
                sticker_mgr = StickerManager(stickers_dir)
            categories, _ = sticker_mgr.scan_catalog()
            existing_rel_paths: list[str] = []
            for files in categories.values():
                for file_path in files:
                    try:
                        existing_rel_paths.append(file_path.relative_to(stickers_dir).as_posix())
                    except ValueError:
                        continue
            summary["stickers_pruned"] = sticker_ocr_cache.prune_missing(existing_rel_paths)
    except Exception as exc:
        logger.warning("表情包 OCR 侧车缓存增量维护异常（已静默降级）: %s", type(exc).__name__)

    return summary
