"""兼容重导出壳：本地内容资产实现已按域拆入 `core/assets/`。

`src/` 内新代码禁止继续从 `core.content_assets` 导入（由 AST 守卫锁定），
本文件仅为外部调用方与过渡期测试保留 100% 等价导出。
"""

from __future__ import annotations

from core.assets import (
    STICKER_OCR_CACHE_SCHEMA_VERSION,
    CatchphraseEntry,
    CatchphraseManager,
    FoodEntry,
    FoodLexiconManager,
    MemeManager,
    MemeMatch,
    MemeRule,
    PersonaLoreEntry,
    PersonaLoreManager,
    StickerManager,
    StickerOcrCache,
    StickerOcrEntry,
    StickerScanTarget,
    extract_sticker_tag,
    in_time_window,
    match_persona_lore,
)

__all__ = [
    "CatchphraseEntry",
    "CatchphraseManager",
    "FoodEntry",
    "FoodLexiconManager",
    "MemeManager",
    "MemeMatch",
    "MemeRule",
    "PersonaLoreEntry",
    "PersonaLoreManager",
    "STICKER_OCR_CACHE_SCHEMA_VERSION",
    "StickerManager",
    "StickerOcrCache",
    "StickerOcrEntry",
    "StickerScanTarget",
    "extract_sticker_tag",
    "in_time_window",
    "match_persona_lore",
]
