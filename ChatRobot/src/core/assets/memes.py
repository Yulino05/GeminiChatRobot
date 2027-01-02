"""热梗/谐音/黑话词典热加载与 0 Token 本地关键词命中管理。"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any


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
