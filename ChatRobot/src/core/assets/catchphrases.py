"""二次元口癖池热加载与按会话去重抽签管理。"""

from __future__ import annotations

import random
from collections import deque
from dataclasses import dataclass
from pathlib import Path

from core.identifiers import SessionId, normalize_session_id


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
