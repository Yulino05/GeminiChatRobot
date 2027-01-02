"""本地内容资产管理器子包：按域拆分为 lore / stickers / sticker_ocr / catchphrases / memes / foods。"""

from __future__ import annotations

from core.assets.catchphrases import CatchphraseEntry, CatchphraseManager
from core.assets.foods import FoodEntry, FoodLexiconManager
from core.assets.lore import (
    PersonaLoreEntry,
    PersonaLoreManager,
    in_time_window,
    match_persona_lore,
)
from core.assets.memes import MemeManager, MemeMatch, MemeRule
from core.assets.sticker_ocr import (
    STICKER_OCR_CACHE_SCHEMA_VERSION,
    StickerOcrCache,
    StickerOcrEntry,
    StickerScanTarget,
)
from core.assets.stickers import StickerManager, extract_sticker_tag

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
