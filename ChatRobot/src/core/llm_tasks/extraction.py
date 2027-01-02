"""成员画像/关系抽取与主人深层记忆抽取领域任务及其本地结构校验。"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any

from core.llm_context import (
    OWNER_MEM_EXTRACT_MAX_OUTPUT_TOKENS,
    OWNER_MEMORIES_SCHEMA,
    PROFILE_EXTRACT_MAX_OUTPUT_TOKENS,
    PROFILE_RELATIONS_SCHEMA,
    TEMP_STRUCTURED,
    format_history,
    format_profiles,
    format_relations,
)
from core.llm_providers import ModelSlot, ProviderCapability
from core.llm_tasks.protocol import LLMTaskGateway
from core.memory import OwnerMemory, StoredMessage, UserProfile, UserRelation

logger = logging.getLogger(__name__)


def validate_profile_items(raw_items: list[Any]) -> list[dict[str, Any]]:
    """校验群友画像提炼项的必填键与字段类型。"""
    validated: list[dict[str, Any]] = []
    for item in raw_items:
        if not isinstance(item, dict) or "user_id" not in item or "traits" not in item:
            raise ValueError("profiles 项缺少 user_id 或 traits")
        if not isinstance(item["user_id"], str) or not isinstance(item["traits"], str):
            raise ValueError("profiles 项字段类型错误")
        validated.append(dict(item))
    return validated


def validate_relation_items(raw_items: list[Any]) -> list[dict[str, Any]]:
    """校验群友关系提炼项的必填键与字段类型。"""
    validated: list[dict[str, Any]] = []
    for item in raw_items:
        required = ("user_a", "user_b", "relation")
        if not isinstance(item, dict) or any(key not in item for key in required):
            raise ValueError("relations 项缺少 user_a、user_b 或 relation")
        if any(not isinstance(item[key], str) for key in required):
            raise ValueError("relations 项字段类型错误")
        validated.append(dict(item))
    return validated


def validate_memory_items(raw_items: list[Any]) -> list[dict[str, Any]]:
    """校验主人深层记忆提炼项的必填键与字段类型。"""
    validated: list[dict[str, Any]] = []
    required = ("category", "content", "share_in_group", "event_mmdd", "ttl_days")
    for item in raw_items:
        if not isinstance(item, dict) or any(key not in item for key in required):
            raise ValueError("memories 项缺少必填字段")
        if not isinstance(item["category"], str) or not isinstance(item["content"], str):
            raise ValueError("memories 项 category 或 content 类型错误")
        if not isinstance(item["share_in_group"], bool):
            raise ValueError("memories 项 share_in_group 类型错误")
        if item["event_mmdd"] is not None and not isinstance(item["event_mmdd"], str):
            raise ValueError("memories 项 event_mmdd 类型错误")
        if item["ttl_days"] is not None and (
            isinstance(item["ttl_days"], bool) or not isinstance(item["ttl_days"], int)
        ):
            raise ValueError("memories 项 ttl_days 类型错误")
        validated.append(dict(item))
    return validated


def format_existing_owner_memories(existing_memories: Sequence[OwnerMemory]) -> str:
    """将已有主人深层记忆格式化为提炼提示词上下文块。"""
    if not existing_memories:
        return "（暂无）"
    old_lines = [
        f"- [{m.category}]{'(' + m.event_mmdd + ')' if m.event_mmdd else ''} {m.content}"
        f"（{'可跨群' if m.share_in_group else '仅私聊'}）"
        for m in existing_memories
    ]
    return "\n".join(old_lines)


async def extract_profiles_and_relations(
    gateway: LLMTaskGateway,
    *,
    messages: Sequence[StoredMessage],
    existing_profiles: Sequence[UserProfile],
    existing_relations: Sequence[UserRelation],
    session_id: str = "",
) -> dict[str, list[dict[str, Any]]] | None:
    """从近期群聊中低频提炼确定性高的成员性格/喜好与成员间关系（返回严格 JSON）。"""
    if not messages:
        return {"profiles": [], "relations": []}

    transcript = format_history(messages)
    old_profiles = format_profiles(existing_profiles) or "（暂无）"
    old_relations = format_relations(existing_relations) or "（暂无）"

    prompt = gateway._templates().render(
        "profile_extract_prompt",
        old_profiles=old_profiles,
        old_relations=old_relations,
        transcript=transcript,
    )

    data = await gateway.generate_structured_json(
        prompt=prompt,
        response_schema=PROFILE_RELATIONS_SCHEMA,
        operation="群友性格与关系提炼",
        temperature=TEMP_STRUCTURED,
        max_output_tokens=PROFILE_EXTRACT_MAX_OUTPUT_TOKENS,
        thinking_level=getattr(gateway.settings, "gemini_bg_thinking_level", "medium") or "medium",
        session_id=session_id,
    )
    if data is None:
        return None
    try:
        if not isinstance(data, dict):
            raise ValueError("群友提炼结果根对象不是 object")
        raw_profiles = data["profiles"]
        raw_relations = data["relations"]
        if not isinstance(raw_profiles, list) or not isinstance(raw_relations, list):
            raise ValueError("群友提炼结果缺少 profiles 或 relations 数组")
        profiles = validate_profile_items(raw_profiles)
        relations = validate_relation_items(raw_relations)
        return {"profiles": profiles, "relations": relations}
    except (KeyError, TypeError, ValueError) as exc:
        ev = gateway._report_error(
            operation="群友性格与关系提炼本地校验",
            model=gateway._resolve_primary_model(ModelSlot.BACKGROUND),
            exc=exc,
            session_id=session_id,
            provider=gateway.router.primary_name,
            capability=ProviderCapability.BACKGROUND_STRUCTURED.value,
        )
        logger.warning("群友提炼结果校验失败 [%s] %s: %s", ev.error_id, ev.category, ev.summary)
        return None


async def extract_owner_memories(
    gateway: LLMTaskGateway,
    *,
    messages: Sequence[StoredMessage],
    existing_memories: Sequence[OwnerMemory],
    current_time_str: str,
    session_id: str = "",
) -> list[dict[str, Any]] | None:
    """从主人私聊中提炼高价值深层记忆胶囊，自动分级私密性。"""
    if not messages:
        return []

    transcript = format_history(messages)
    old_block = format_existing_owner_memories(existing_memories)

    prompt = gateway._templates().render(
        "owner_memory_extract_prompt",
        current_time_str=current_time_str,
        old_block=old_block,
        transcript=transcript,
    )

    data = await gateway.generate_structured_json(
        prompt=prompt,
        response_schema=OWNER_MEMORIES_SCHEMA,
        operation="主人深层记忆提炼",
        temperature=TEMP_STRUCTURED,
        max_output_tokens=OWNER_MEM_EXTRACT_MAX_OUTPUT_TOKENS,
        thinking_level=getattr(gateway.settings, "gemini_bg_thinking_level", "medium") or "medium",
        session_id=session_id,
    )
    if data is None:
        return None
    try:
        if not isinstance(data, dict) or not isinstance(data["memories"], list):
            raise ValueError("主人记忆提炼结果缺少 memories 数组")
        return validate_memory_items(data["memories"])
    except (KeyError, TypeError, ValueError) as exc:
        ev = gateway._report_error(
            operation="主人深层记忆提炼本地校验",
            model=gateway._resolve_primary_model(ModelSlot.BACKGROUND),
            exc=exc,
            session_id=session_id,
            provider=gateway.router.primary_name,
            capability=ProviderCapability.BACKGROUND_STRUCTURED.value,
        )
        logger.warning("主人记忆提炼结果校验失败 [%s] %s: %s", ev.error_id, ev.category, ev.summary)
        return None
