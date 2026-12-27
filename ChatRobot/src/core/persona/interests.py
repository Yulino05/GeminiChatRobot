"""MUAI Phase 2：可培养兴趣演化、反回音室独立探索配额与 0 Token 唤醒词导出。"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any

from core.context_attention import AttentionKeywordRule
from core.memory.interest_store import VALID_ORIGIN_TYPES, InterestRepository
from core.memory.models import InterestItem
from core.persona.instance_manager import PresetData

logger = logging.getLogger(__name__)

VALID_INTEREST_DELTAS: frozenset[int] = frozenset({-10, -5, 0, 5, 10})

# 原生 Structured Outputs Schema（对应 MUAI_PLAN.md Phase 2）
INTEREST_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "ARRAY",
    "items": {
        "type": "OBJECT",
        "properties": {
            "topic": {"type": "STRING"},
            "delta": {"type": "INTEGER", "minimum": -10, "maximum": 10},
            "origin_type": {
                "type": "STRING",
                "enum": ["owner_shared", "group_chat", "independent_explore"],
            },
            "origin_note": {"type": "STRING", "nullable": True},
            "stance_note": {"type": "STRING"},
        },
        "required": ["topic", "delta", "origin_type", "stance_note"],
    },
}

StructuredCaller = Callable[[str, dict[str, Any]], Awaitable[Any]]


class InterestService:
    """管理兴趣演化评估、同义合并、遗忘衰减、反回音室配额与唤醒词导出。"""

    def __init__(
        self,
        store: InterestRepository,
        preset: PresetData,
        prompt_path: Path | str,
        *,
        llm_caller: StructuredCaller | None = None,
        error_cooldown_seconds: int = 300,
    ) -> None:
        self.store = store
        self.preset = preset
        self.prompt_path = Path(prompt_path)
        self._llm_caller = llm_caller
        self._error_cooldown_seconds = max(0, int(error_cooldown_seconds))
        self._last_error_ts: int = 0

    def _format_curiosity_tendency(self) -> str:
        knobs = self.preset.knobs
        return (
            f"独立探索倾向：{knobs.curiosity_ratio:.2f}（0-1）；"
            f"温和分歧倾向：{knobs.mild_dissent_level:.2f}（0-1）；"
            f"关注视角：{knobs.video_focus}"
        )

    def _format_current_interests(self) -> str:
        items = self.store.list_interests(limit=60)
        if not items:
            return "（当前暂无已记录兴趣）"
        lines = []
        for item in items:
            stance = f"｜看法：{item.stance_note}" if item.stance_note else ""
            lines.append(f"- {item.topic}（分数：{item.score:.0f}，来源：{item.origin_type}{stance}）")
        return "\n".join(lines)

    def render_prompt(self, recent_materials: str) -> str:
        raw_tpl = self.prompt_path.read_text(encoding="utf-8")
        return (
            raw_tpl.replace("{{persona_name}}", self.preset.display_name)
            .replace("{{curiosity_and_taste_tendency}}", self._format_curiosity_tendency())
            .replace("{{current_interests_list}}", self._format_current_interests())
            .replace("{{recent_messages_or_materials}}", (recent_materials or "").strip() or "（无）")
            .strip()
        )

    def apply_llm_updates(
        self,
        raw_items: Any,
        *,
        now_ts: int | None = None,
        weight: float = 1.0,
    ) -> list[InterestItem]:
        """严格校验并应用结构化兴趣更新：空数组不写库，畸形或非枚举 delta 安全丢弃；支持来源权重缩放。"""
        if not isinstance(raw_items, list) or not raw_items:
            return []

        ts = int(now_ts if now_ts is not None else time.time())
        eff_weight = max(0.0, float(weight))
        updated: list[InterestItem] = []

        for entry in raw_items:
            if not isinstance(entry, dict):
                continue

            topic = str(entry.get("topic") or "").strip()
            if not topic:
                continue

            # 严禁 bool 混入 int（Python 中 isinstance(True, int) 为 True）
            raw_delta = entry.get("delta")
            if isinstance(raw_delta, bool) or not isinstance(raw_delta, int):
                continue
            if raw_delta not in VALID_INTEREST_DELTAS:
                continue

            origin_type = str(entry.get("origin_type") or "").strip()
            if origin_type not in VALID_ORIGIN_TYPES:
                continue

            raw_origin_note = entry.get("origin_note")
            origin_note = str(raw_origin_note).strip() if isinstance(raw_origin_note, str) else ""
            stance_note = str(entry.get("stance_note") or "").strip()[:30]
            weighted_delta = round(raw_delta * eff_weight, 2)

            existing = self.store.find_by_normalized_topic(topic)
            if existing is not None:
                new_score = max(0.0, min(100.0, existing.score + weighted_delta))
                saved = self.store.upsert_interest(
                    topic=existing.topic,
                    score=new_score,
                    origin_type=existing.origin_type,
                    origin_note=existing.origin_note or origin_note,
                    stance_note=stance_note or existing.stance_note,
                    last_mentioned_ts=ts,
                    updated_at=ts,
                )
                updated.append(saved)
            else:
                # 对未建档的新主题，delta == 0 或缩放后为 0 视为无实质兴趣波动，不写脏数据
                if raw_delta == 0 or weighted_delta == 0.0:
                    continue
                init_score = max(0.0, min(100.0, 50.0 + weighted_delta))
                saved = self.store.upsert_interest(
                    topic=topic,
                    score=init_score,
                    origin_type=origin_type,
                    origin_note=origin_note,
                    stance_note=stance_note,
                    last_mentioned_ts=ts,
                    updated_at=ts,
                )
                updated.append(saved)

        return updated

    async def evaluate_and_update(
        self,
        recent_materials: str,
        *,
        now_ts: int | None = None,
        weight: float = 1.0,
    ) -> list[InterestItem]:
        """调用后台结构化模型评估兴趣变化并安全落库（异常静默降级 + 短冷却，不脏写）。"""
        if not (recent_materials or "").strip() or self._llm_caller is None:
            return []
        ts = int(now_ts if now_ts is not None else time.time())
        if self._last_error_ts > 0 and (ts - self._last_error_ts) < self._error_cooldown_seconds:
            return []
        prompt = self.render_prompt(recent_materials)
        try:
            raw_result = await self._llm_caller(prompt, INTEREST_RESPONSE_SCHEMA)
        except Exception as exc:
            self._last_error_ts = ts
            logger.warning("后台兴趣演化调用异常，已静默降级: %s", exc)
            return []
        if raw_result is None:
            self._last_error_ts = ts
            return []
        return self.apply_llm_updates(raw_result, now_ts=ts, weight=weight)

    def decay_stale_interests(
        self,
        now_ts: int,
        *,
        inactive_days: int = 7,
        decay_points: float = 5.0,
    ) -> int:
        return self.store.apply_decay(
            now_ts,
            inactive_days=inactive_days,
            decay_points=decay_points,
        )

    def get_active_wakeup_keywords(self, min_score: float = 60.0) -> list[tuple[str, float]]:
        """导出活跃兴趣作为 0 Token 唤醒词列表 `(keyword, weight)`。"""
        return self.store.get_active_wakeup_keywords(min_score=min_score)

    def merge_with_attention_rules(
        self,
        static_rules: Sequence[AttentionKeywordRule],
        *,
        min_score: float = 60.0,
    ) -> list[AttentionKeywordRule]:
        """将动态高分兴趣与既有 `AttentionKeywordManager` 静态规则合并（避免重复词）。"""
        result: list[AttentionKeywordRule] = list(static_rules)
        existing_keywords = {
            kw.strip().lower()
            for rule in static_rules
            for kw in rule.keywords
            if kw.strip()
        }

        for topic, raw_weight in self.get_active_wakeup_keywords(min_score=min_score):
            key = topic.strip().lower()
            if not key or key in existing_keywords:
                continue
            # 将兴趣权重映射到 AttentionKeywordRule 的有效区间 [0.25, 0.55] 并打上 source="interest" 标记
            mapped_weight = round(max(0.25, min(0.55, raw_weight * 0.55)), 3)
            result.append(
                AttentionKeywordRule(
                    keywords=[topic],
                    weight=mapped_weight,
                    source="interest",
                )
            )
            existing_keywords.add(key)
        return result

    def compute_independent_explore_quota(self, total_slots: int = 10) -> int:
        """反回音室独立探索配额计算接口（纯本地，不发起联网请求）。"""
        slots = max(1, int(total_slots))
        ratio = max(0.0, min(1.0, float(self.preset.knobs.curiosity_ratio)))
        return max(0, min(slots, round(slots * ratio)))
