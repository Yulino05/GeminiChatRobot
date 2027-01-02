"""投喂食物词典热加载与别名解析管理。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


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
