"""无 SDK I/O 的聊天提示词组装与 LLM 请求配置构建。

本模块只根据设置、模板和已准备好的上下文构造供应商无关请求数据，不导入
任何具体厂商 SDK、不执行网络调用，也不负责失败降级。
"""

from __future__ import annotations

import base64
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from core.config import Settings
from core.llm_providers.protocol import (
    LLMRequest,
    LLMResponse,
    ModelSlot,
    ProviderCapability,
    ProviderMessage,
    ProviderPart,
    ToolDefinition,
)
from core.memory import StoredMessage, UserProfile, UserRelation
from core.pacing import (
    PreparedImage,
    format_current_time,
    format_timestamp,
    resolve_reply_length_profile,
)
from core.prompt_templates import PromptTemplateManager

TEMP_CHAT: float = 0.85
TEMP_SKILL_DEFAULT: float = 0.6
TEMP_SUMMARY: float = 0.5
TEMP_ONLINE_LOOKUP: float = 0.4
TEMP_STRUCTURED: float = 0.2
SKILL_MIN_MAX_OUTPUT_TOKENS: int = 600
CHANGELOG_MIN_MAX_OUTPUT_TOKENS: int = 450
CAPTION_MAX_OUTPUT_TOKENS: int = 256
SUMMARY_MAX_OUTPUT_TOKENS: int = 1200
PROFILE_EXTRACT_MAX_OUTPUT_TOKENS: int = 4096
OWNER_MEM_EXTRACT_MAX_OUTPUT_TOKENS: int = 1200
ONLINE_SEARCH_MAX_OUTPUT_TOKENS: int = 650
DEFAULT_EMBED_DIM: int = 768
MAX_TOOL_ROUNDS: int = 2
THINKING_LEVEL_MIN_OUTPUT_TOKENS: dict[str, int] = {
    "minimal": 512,
    "low": 1024,
    "medium": 2048,
    "high": 4096,
    "xhigh": 8192,
}
_VALID_THINKING_LEVELS: frozenset[str] = frozenset(THINKING_LEVEL_MIN_OUTPUT_TOKENS.keys())


@dataclass
class ChatPromptData:
    contents: list[Any]
    config_kwargs: dict[str, Any]
    thinking_level: str
    has_skill_mode: bool
    messages: tuple[ProviderMessage, ...] = ()
    system_instruction: str = ""
    temperature: float = TEMP_CHAT
    max_output_tokens: int = 0
    tools: tuple[ToolDefinition, ...] = ()

    def to_llm_request(
        self,
        *,
        model: str = "",
        model_slot: ModelSlot | str = ModelSlot.CHAT,
        capability: ProviderCapability | str = ProviderCapability.CHAT,
    ) -> LLMRequest:
        """转换为供应商无关的 LLMRequest。"""
        return LLMRequest(
            model=model,
            messages=self.messages,
            temperature=self.temperature,
            thinking_level=self.thinking_level or None,
            max_output_tokens=self.max_output_tokens or None,
            tools=self.tools,
            system_instruction=self.system_instruction,
            capability=capability,
            model_slot=model_slot,
        )


def build_thinking_config(thinking_level: str) -> Any:
    """构造供应商无关的思考档位字典，无效档位返回 None。"""
    level = (thinking_level or "").strip().lower()
    if level not in _VALID_THINKING_LEVELS:
        return None
    return {"thinking_level": level.upper()}


def apply_thinking_token_floor(max_tokens: int, thinking_level: str) -> int:
    """为思考等级提供最低输出预算。"""
    floor = THINKING_LEVEL_MIN_OUTPUT_TOKENS.get((thinking_level or "").strip().lower(), 0)
    return max(int(max_tokens), floor)


def extract_text(response: Any) -> str:
    """从中性或兼容响应对象中安全提取纯文本。"""
    if isinstance(response, LLMResponse):
        return (response.text or "").strip()
    parts_text: list[str] = []
    candidates = getattr(response, "candidates", None) or []
    if candidates:
        content = getattr(candidates[0], "content", None)
        parts = getattr(content, "parts", None) or []
        if parts:
            for part in parts:
                if getattr(part, "thought", False):
                    continue
                text = getattr(part, "text", None)
                if text:
                    parts_text.append(str(text))
            return "".join(parts_text).strip()
    return str(getattr(response, "text", None) or "").strip()


def extract_function_calls(response: Any) -> list[Any]:
    """从中性或兼容响应对象中提取 Function Calling 调用数据。"""
    if isinstance(response, LLMResponse):
        return [(call.name, dict(call.arguments)) for call in response.tool_calls]
    calls: list[Any] = []
    candidates = getattr(response, "candidates", None) or []
    if candidates:
        content = getattr(candidates[0], "content", None)
        for part in getattr(content, "parts", None) or []:
            function_call = getattr(part, "function_call", None)
            if function_call is not None and getattr(function_call, "name", None):
                raw_args = getattr(function_call, "args", None)
                args_dict = dict(raw_args) if isinstance(raw_args, Mapping) else {}
                calls.append((str(function_call.name), args_dict))
    return calls


def _schema_to_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    converter = getattr(value, "to_json_dict", None)
    if callable(converter):
        converted = converter()
        if isinstance(converted, Mapping):
            return dict(converted)
    return {}


def _normalize_tool_definitions(declarations: Sequence[Any]) -> tuple[ToolDefinition, ...]:
    normalized: list[ToolDefinition] = []
    for item in declarations or ():
        if isinstance(item, ToolDefinition):
            normalized.append(item)
            continue
        if isinstance(item, Mapping):
            name = str(item.get("name", "") or "").strip()
            if not name:
                continue
            normalized.append(
                ToolDefinition(
                    name=name,
                    description=str(item.get("description", "") or ""),
                    parameters=_schema_to_dict(item.get("parameters", {})),
                )
            )
            continue
        name = str(getattr(item, "name", "") or "").strip()
        if not name:
            continue
        normalized.append(
            ToolDefinition(
                name=name,
                description=str(getattr(item, "description", "") or ""),
                parameters=_schema_to_dict(getattr(item, "parameters", {})),
            )
        )
    return tuple(normalized)


def _decode_inline_bytes(raw_data: Any) -> bytes:
    if isinstance(raw_data, (bytes, bytearray)):
        return bytes(raw_data)
    if isinstance(raw_data, str) and raw_data:
        try:
            return base64.b64decode(raw_data)
        except Exception:
            return b""
    return b""


def _raw_part_to_provider_part(part: Any) -> ProviderPart | None:
    if isinstance(part, ProviderPart):
        return part
    if isinstance(part, str):
        return ProviderPart(kind="text", text=part)
    if isinstance(part, Mapping):
        if "text" in part:
            return ProviderPart(kind="text", text=str(part.get("text", "")))
        inline = part.get("inlineData") or part.get("inline_data")
        if isinstance(inline, Mapping):
            mime_type = str(inline.get("mimeType") or inline.get("mime_type") or "image/jpeg")
            data = _decode_inline_bytes(inline.get("data"))
            return ProviderPart(kind="image", data=data, mime_type=mime_type)
    text = getattr(part, "text", None)
    if text is not None:
        return ProviderPart(kind="text", text=str(text))
    inline_attr = getattr(part, "inline_data", None)
    if inline_attr is not None:
        return ProviderPart(
            kind="image",
            data=_decode_inline_bytes(getattr(inline_attr, "data", b"")),
            mime_type=str(getattr(inline_attr, "mime_type", "image/jpeg") or "image/jpeg"),
        )
    return None


def _native_contents_to_messages(
    contents: Sequence[Mapping[str, Any]],
) -> tuple[ProviderMessage, ...]:
    messages: list[ProviderMessage] = []
    for item in contents:
        role = str(item.get("role", "user") or "user")
        parts: list[ProviderPart] = []
        for raw_part in item.get("parts", ()) or ():
            converted = _raw_part_to_provider_part(raw_part)
            if converted is not None:
                parts.append(converted)
        messages.append(ProviderMessage(role=role, parts=tuple(parts)))
    return tuple(messages)


def format_history(messages: Sequence[StoredMessage]) -> str:
    lines: list[str] = []
    for message in messages:
        timestamp = format_timestamp(message.created_at)
        text = message.content or "[非文本消息]"
        if message.image_caption:
            text = f"{text}（图片/表情包内容：{message.image_caption}）"
        speaker = (
            f"{message.nickname}(ID:{message.user_id})"
            if message.role == "user"
            else message.nickname
        )
        lines.append(f"[{timestamp}] {speaker}: {text}")
    return "\n".join(lines)


def format_profiles(profiles: Sequence[UserProfile]) -> str:
    if not profiles:
        return ""
    lines: list[str] = []
    for profile in profiles:
        parts: list[str] = []
        if profile.traits:
            parts.append(f"性格/喜好：{profile.traits}")
        if profile.memo:
            parts.append(f"备注：{profile.memo}")
        if parts:
            lines.append(f"- {profile.nickname}(ID:{profile.user_id})：{'；'.join(parts)}")
    return "\n".join(lines)


def format_relations(relations: Sequence[UserRelation]) -> str:
    if not relations:
        return ""
    return "\n".join(
        f"- {relation.nick_a}(ID:{relation.user_a}) ↔ {relation.nick_b}(ID:{relation.user_b})：{relation.relation}"
        for relation in relations
        if relation.relation
    )


def build_chat_prompt(
    *,
    settings: Settings,
    templates: PromptTemplateManager,
    recent_messages: Sequence[StoredMessage],
    current_sender: str,
    current_content: str,
    current_sender_is_owner: bool,
    speaker_cards: str,
    skill_context: str,
    skill_guidance: str,
    skill_temperature: float | None,
    skill_min_output_tokens: int,
    knowledge_context: str,
    meme_context: str,
    is_knowledge_query: bool,
    images: Sequence[PreparedImage],
    quoted_context: str,
    profiles: Sequence[UserProfile],
    relations: Sequence[UserRelation],
    is_direct: bool,
    is_private: bool,
    allow_pass: bool,
    available_stickers: Sequence[str],
    catchphrase_hint: str,
    attention_context_block: str,
    owner_memory_context: str,
    changelog_context: str,
    self_knowledge_context: str,
    is_question_mode: bool,
    system_instruction_override: str | Mapping[str, Any],
    dynamic_tail_cue: str,
    function_declarations: Sequence[ToolDefinition | Any],
    native_contents: Sequence[dict[str, Any]] | None,
    thinking_level_override: str = "",
    affect_length_guidance: str = "",
    affect_max_output_tokens: int = 0,
    web_search_context: str = "",
) -> ChatPromptData:
    tpl = templates
    native_mode = bool(native_contents)
    prompt_sections: list[str] = []
    if not native_mode:
        prompt_sections.append(f"【当前时间】\n{format_current_time()}")

    if owner_memory_context:
        prompt_sections.append(owner_memory_context)

    profile_block = format_profiles(profiles)
    if profile_block:
        profile_title = "【你记住的对方性格与备注】" if is_private else "【本群在场成员性格与备注】"
        prompt_sections.append(f"{profile_title}\n{profile_block}")

    relation_block = format_relations(relations)
    if relation_block and not is_private:
        prompt_sections.append(f"【本群在场成员之间的关系】\n{relation_block}")

    if not native_mode:
        if attention_context_block:
            prompt_sections.append(attention_context_block)
        else:
            history_block = format_history(recent_messages)
            if history_block:
                history_title = "【最近的私聊记录】" if is_private else "【最近的群聊记录】"
                prompt_sections.append(f"{history_title}\n{history_block}")

    if quoted_context:
        prompt_sections.append(f"【当前消息引用的原消息】\n{quoted_context}")

    if speaker_cards:
        prompt_sections.append(
            f"【当前对话对象（请根据用户 ID 准确区分是谁，不要把不同人混为一谈）】\n{speaker_cards}"
        )

    effective_skill_block = skill_context or (
        f"【参考知识库资料（请优先依据以下资料准确回答，资料未提及的不要编造）】\n{knowledge_context}"
        if knowledge_context
        else ""
    )
    has_skill_mode = bool(effective_skill_block or is_knowledge_query or skill_guidance)
    if effective_skill_block:
        prompt_sections.append(effective_skill_block)

    if meme_context:
        prompt_sections.append(
            "【命中的热梗/谐音/黑话词典（请瞬间听懂并自然接梗，不要生硬背诵词典定义）】\n"
            f"{meme_context}"
        )

    if changelog_context:
        prompt_sections.append(changelog_context)

    if self_knowledge_context:
        prompt_sections.append(self_knowledge_context)

    cleaned_web_search = str(web_search_context or "").strip()
    if cleaned_web_search:
        prompt_sections.append(cleaned_web_search)

    slim_native_mode = (
        native_mode and str(getattr(settings, "prompt_profile", "full")).lower() == "slim"
    )
    if current_sender_is_owner:
        trigger_hint = f"主人「{current_sender}」正在和你对话"
    elif is_private:
        trigger_hint = f"好友「{current_sender}」正在和你一对一私聊"
    elif is_direct:
        trigger_hint = f"群友「{current_sender}」正在直接和你搭话（或提到了你）"
    else:
        trigger_hint = f"群友「{current_sender}」在群里发了消息，你决定自然地插一句嘴互动"

    image_hint = (
        f"\n本次附带了 {len(images)} 张图片或表情包（若是多格横向拼接图，代表动图表情包的连续关键帧），请结合图里的画面、文字和情绪来接话。"
        if images
        else ""
    )

    length_profile = resolve_reply_length_profile(
        verbosity=settings.reply_verbosity,
        text=current_content,
        is_direct=is_direct,
        has_images=bool(images),
    )
    custom_length = tpl.get(f"length_{length_profile.mode}")
    length_guidance = custom_length or length_profile.guidance
    max_tokens = length_profile.max_output_tokens

    cleaned_affect_length = str(affect_length_guidance or "").strip()
    resolved_affect_max_tokens = (
        0
        if isinstance(affect_max_output_tokens, bool)
        else max(0, int(affect_max_output_tokens or 0))
    )

    if has_skill_mode:
        if skill_guidance:
            length_guidance = skill_guidance
        max_tokens = max(
            max_tokens,
            skill_min_output_tokens or SKILL_MIN_MAX_OUTPUT_TOKENS,
        )
    elif changelog_context:
        length_guidance = tpl.get("changelog_guidance")
        max_tokens = max(max_tokens, CHANGELOG_MIN_MAX_OUTPUT_TOKENS)
    elif self_knowledge_context:
        if cleaned_affect_length:
            length_guidance = (
                cleaned_affect_length
                if cleaned_affect_length.startswith("【")
                else f"【字数控制】{cleaned_affect_length}"
            )
        max_tokens = max(max_tokens, 380, resolved_affect_max_tokens)
    else:
        if cleaned_affect_length:
            length_guidance = (
                cleaned_affect_length
                if cleaned_affect_length.startswith("【")
                else f"【字数控制】{cleaned_affect_length}"
            )
        if resolved_affect_max_tokens > 0:
            if custom_length:
                # 显式模板 length_* 覆盖下仅允许放宽上限，严禁静默压低原有预算
                max_tokens = max(max_tokens, resolved_affect_max_tokens)
            else:
                max_tokens = resolved_affect_max_tokens

    sticker_hint = ""
    if available_stickers:
        from core.content_assets import StickerManager

        if native_mode and str(getattr(settings, "prompt_profile", "full")).lower() == "slim":
            # 原生多轮 Slim 只需要候选标签，详细释义会把尾部膨胀成 14 行。
            sticker_hint = f"\n[表情包可用：{'/'.join(str(item) for item in available_stickers)}]"
        else:
            cats = StickerManager.format_candidates_for_prompt(available_stickers)
            sticker_only_note = "" if has_skill_mode else tpl.get("sticker_only_note")
            rendered_sticker = tpl.render(
                "sticker_hint",
                categories=cats,
                sticker_only_note=sticker_only_note,
            )
            sticker_hint = f"\n{rendered_sticker}" if rendered_sticker else ""

    bubble_hint = ""
    if (
        settings.split_reply_bubbles
        and not has_skill_mode
        and (is_direct or is_private)
        and length_profile.mode not in {"short", "ambient"}
    ):
        raw_bubble = tpl.get("bubble_hint")
        bubble_hint = f"\n{raw_bubble}" if raw_bubble else ""

    pass_hint = ""
    if allow_pass and not has_skill_mode:
        raw_pass = tpl.get("pass_hint")
        pass_hint = f"\n{raw_pass}" if raw_pass else ""

    catchphrase_block = ""
    if catchphrase_hint:
        rendered_cp = tpl.render("catchphrase_hint", catchphrase=catchphrase_hint)
        catchphrase_block = f"\n{rendered_cp}" if rendered_cp else ""

    question_hint = ""
    if is_question_mode and not has_skill_mode:
        question_hint = (
            "\n【当前为提问模式】对方正在认真问你问题：请先正面、准确、清晰地回答核心问题，"
            "再保持自然口语感；不要用撒娇、卖萌或“才不告诉你”回避问题。"
        )

    if dynamic_tail_cue:
        prompt_sections.append(dynamic_tail_cue.strip())

    if native_mode:
        if slim_native_mode:
            scene_label = "主人" if current_sender_is_owner else ("好友" if is_private else "群友")
            trigger_guidance = (
                f"【回复场景】{scene_label}{image_hint}\n\n"
                f"{length_guidance}{question_hint}{bubble_hint}{pass_hint}{catchphrase_block}{sticker_hint}\n"
                f"请以「{settings.bot_name}」的身份直接回复："
            )
        else:
            trigger_guidance = (
                f"【回复场景】\n{trigger_hint}{image_hint}\n\n"
                f"{length_guidance}{question_hint}{bubble_hint}{pass_hint}{catchphrase_block}{sticker_hint}\n"
                f"请以「{settings.bot_name}」的身份直接回复："
            )
    else:
        trigger_guidance = (
            f"【当前触发消息】\n{trigger_hint}：\n{current_sender}: {current_content}{image_hint}\n\n"
            f"{length_guidance}{question_hint}{bubble_hint}{pass_hint}{catchphrase_block}{sticker_hint}\n"
            f"请以「{settings.bot_name}」的身份直接回复："
        )

    if native_mode:
        # 历史 user/model 轮次由 ReplyPipeline 折叠完成。其余动态上下文
        # 追加到最后一条 user，避免在历史前缀中混入当前时间或状态。
        native_tail = "\n\n".join([*prompt_sections, trigger_guidance]).strip()
        contents: list[Any] = [
            {
                "role": str(item.get("role", "user")),
                "parts": [
                    dict(part) if isinstance(part, Mapping) else part
                    for part in item.get("parts", [])
                ],
            }
            for item in (native_contents or [])
        ]
        if contents and native_tail:
            last_parts = contents[-1].setdefault("parts", [])
            text_part = next(
                (part for part in last_parts if isinstance(part, dict) and "text" in part),
                None,
            )
            if text_part is None:
                last_parts.insert(0, {"text": native_tail})
            else:
                text_part["text"] = f"{text_part.get('text', '').rstrip()}\n\n{native_tail}"
        messages = _native_contents_to_messages(contents)
    else:
        prompt_text = "\n\n".join([*prompt_sections, trigger_guidance])
        image_parts = [
            ProviderPart(kind="image", data=img.data, mime_type=img.mime_type) for img in images
        ]
        contents = [prompt_text, *image_parts]
        messages = (
            ProviderMessage(
                role="user",
                parts=(ProviderPart(kind="text", text=prompt_text), *image_parts),
            ),
        )

    chat_temp = getattr(settings, "gemini_chat_temperature", TEMP_CHAT)
    temperature = (
        skill_temperature
        if skill_temperature is not None
        else (TEMP_SKILL_DEFAULT if has_skill_mode else chat_temp)
    )
    base_thinking_level = getattr(settings, "gemini_thinking_level", "low") or "low"
    override_thinking_level = str(thinking_level_override or "").strip().lower()
    chat_thinking_level = (
        override_thinking_level
        if override_thinking_level in _VALID_THINKING_LEVELS
        else base_thinking_level
    )
    raw_system_instruction: Any = system_instruction_override
    if isinstance(raw_system_instruction, Mapping):
        # systemInstruction 是独立配置字段，不接受 role=user 的 contents 形状。
        raw_parts = raw_system_instruction.get("parts", [])
        system_instruction = "\n".join(
            str(part.get("text", "")) for part in raw_parts if isinstance(part, Mapping)
        ).strip()
    else:
        system_instruction = str(raw_system_instruction or "").strip() or settings.system_prompt
    effective_max_tokens = apply_thinking_token_floor(max_tokens, chat_thinking_level)
    normalized_tools = (
        _normalize_tool_definitions(function_declarations)
        if function_declarations and not has_skill_mode
        else ()
    )
    config_kwargs: dict[str, Any] = {
        "system_instruction": str(system_instruction),
        "temperature": temperature,
        "max_output_tokens": effective_max_tokens,
    }
    thinking_cfg = build_thinking_config(chat_thinking_level)
    if thinking_cfg is not None:
        config_kwargs["thinking_config"] = thinking_cfg
    if normalized_tools:
        config_kwargs["tools"] = [
            {
                "function_declarations": [
                    {
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": dict(tool.parameters),
                    }
                    for tool in normalized_tools
                ]
            }
        ]
    return ChatPromptData(
        contents=contents,
        config_kwargs=config_kwargs,
        thinking_level=chat_thinking_level,
        has_skill_mode=has_skill_mode,
        messages=messages,
        system_instruction=str(system_instruction),
        temperature=float(temperature),
        max_output_tokens=effective_max_tokens,
        tools=normalized_tools,
    )


PROFILE_RELATIONS_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "profiles": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "user_id": {"type": "STRING"},
                    "traits": {"type": "STRING"},
                },
                "required": ["user_id", "traits"],
            },
        },
        "relations": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "user_a": {"type": "STRING"},
                    "user_b": {"type": "STRING"},
                    "relation": {"type": "STRING"},
                },
                "required": ["user_a", "user_b", "relation"],
            },
        },
    },
    "required": ["profiles", "relations"],
}

OWNER_MEMORIES_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "memories": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "category": {"type": "STRING"},
                    "content": {"type": "STRING"},
                    "share_in_group": {"type": "BOOLEAN"},
                    "event_mmdd": {"type": "STRING", "nullable": True},
                    "ttl_days": {"type": "INTEGER", "nullable": True},
                },
                "required": ["category", "content", "share_in_group", "event_mmdd", "ttl_days"],
            },
        },
    },
    "required": ["memories"],
}


def coerce_contents_to_messages(contents: Any) -> tuple[ProviderMessage, ...]:
    """将文本或中性消息序列归一化为 `tuple[ProviderMessage, ...]`。"""
    if isinstance(contents, ProviderMessage):
        return (contents,)
    if isinstance(contents, str):
        return (ProviderMessage(role="user", parts=(ProviderPart(kind="text", text=contents),)),)
    if isinstance(contents, Sequence) and not isinstance(contents, (bytes, bytearray)):
        messages: list[ProviderMessage] = []
        loose_parts: list[ProviderPart] = []
        for item in contents:
            if isinstance(item, ProviderMessage):
                if loose_parts:
                    messages.append(ProviderMessage(role="user", parts=tuple(loose_parts)))
                    loose_parts.clear()
                messages.append(item)
            elif isinstance(item, ProviderPart):
                loose_parts.append(item)
            elif isinstance(item, str):
                loose_parts.append(ProviderPart(kind="text", text=item))
            elif isinstance(item, Mapping):
                role = str(item.get("role", "user") or "user")
                raw_parts = item.get("parts", ()) or ()
                parts: list[ProviderPart] = []
                for part in raw_parts:
                    if isinstance(part, ProviderPart):
                        parts.append(part)
                    elif isinstance(part, Mapping) and "text" in part:
                        parts.append(ProviderPart(kind="text", text=str(part.get("text", ""))))
                    elif isinstance(part, str):
                        parts.append(ProviderPart(kind="text", text=part))
                messages.append(ProviderMessage(role=role, parts=tuple(parts)))
            else:
                loose_parts.append(ProviderPart(kind="text", text=str(item)))
        if loose_parts:
            messages.append(ProviderMessage(role="user", parts=tuple(loose_parts)))
        if messages:
            return tuple(messages)
    return (
        ProviderMessage(
            role="user",
            parts=(ProviderPart(kind="text", text="" if contents is None else str(contents)),),
        ),
    )
