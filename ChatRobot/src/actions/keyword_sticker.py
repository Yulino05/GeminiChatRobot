"""自然语言互动表情包工具（基于 prompts/keyword_stickers.txt 与 Gemini Function Calling）。"""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from actions.base import ActionContext, ActionTool
from core.content_assets import StickerManager
from core.identifiers import ExternalMessageId, UserId, normalize_user_id
from core.llm_providers.protocol import ToolDefinition

logger = logging.getLogger(__name__)

# 暴露给 Gemini Function Calling 的互动表情包工具函数名
AI_ACTION_TOOL_NAME: str = "trigger_action_sticker"
# 先发吐槽文字再紧接发表情包时的拟人停顿区间（秒）
_ACTION_COMMENT_DELAY_RANGE: tuple[float, float] = (0.35, 0.7)

# 工具描述只保留动作判定所需的最小语义，详细人设统一由 persona_lore 提供。
_COMPACT_TRIGGER_HINTS: dict[str, str] = {
    "攻击": "攻击请求",
    "红温": "被惹红温",
    "顺毛": "安抚贴贴",
    "求投喂": "明确讨吃",
    "装乖": "要求装乖",
    "蔫了": "受挫求哄",
    "收到": "催后答应",
    "晚安": "互道晚安",
    "热化了": "天气炎热",
    "冷到发抖": "天气寒冷",
    "财迷": "红包暴富",
    "玄学许愿": "明确求好运",
}


@dataclass
class ActionStickerRule:
    actions: list[str]
    sticker_ref: str
    description: str = ""


class ActionStickerRuleManager:
    """热读取 prompts/keyword_stickers.txt，维护 AI 可调用的自然语言互动表情包清单。"""

    def __init__(self, file_path: Path | str) -> None:
        self.file_path = Path(file_path)

    def load_rules(self) -> list[ActionStickerRule]:
        if not self.file_path.is_file():
            return []
        try:
            lines = self.file_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []

        rules: list[ActionStickerRule] = []
        for raw_line in lines:
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            parts = [p.strip() for p in line.replace("｜", "|").split("|")]
            if len(parts) < 2:
                continue
            kw_raw = parts[0].replace("，", ",").replace("、", ",")
            actions = [
                k.strip().lstrip("@").strip()
                for k in kw_raw.split(",")
                if k.strip().lstrip("@").strip()
            ]
            sticker_ref = parts[1].strip()
            description = parts[2].strip() if len(parts) >= 3 else ""
            if actions and sticker_ref:
                rules.append(
                    ActionStickerRule(
                        actions=actions,
                        sticker_ref=sticker_ref,
                        description=description,
                    )
                )
        return rules

    def find_rule(self, action_name: str) -> tuple[ActionStickerRule | None, str]:
        cleaned = (action_name or "").strip().lstrip("@").strip()
        if not cleaned:
            return None, ""
        lowered = cleaned.lower()
        rules = self.load_rules()
        for rule in rules:
            for act in rule.actions:
                if act.lower() == lowered:
                    return rule, act
        for rule in rules:
            for act in rule.actions:
                if act.lower() in lowered or lowered in act.lower():
                    return rule, act
        return None, cleaned


class KeywordStickerAction(ActionTool):
    """通过 Function Calling 响应自然语言点名互动并发送对应表情包。"""

    name = "action_sticker_ai"

    def __init__(
        self,
        *,
        rules_path: Path | str,
        stickers: StickerManager,
    ) -> None:
        self.rule_manager = ActionStickerRuleManager(rules_path)
        self.stickers = stickers

    def get_ai_tool_declarations(self) -> list[ToolDefinition]:
        rules = self.rule_manager.load_rules()
        if not rules:
            return []

        action_names: list[str] = []
        rule_hints: list[str] = []
        for rule in rules:
            primary = rule.actions[0]
            action_names.append(primary)
            trigger = _COMPACT_TRIGGER_HINTS.get(primary, "明确要求该动作")
            rule_hints.append(f"{primary}={trigger}")

        actions_list_str = "、".join(action_names)
        rules_summary = "；".join(rule_hints)
        return [
            ToolDefinition(
                name=AI_ACTION_TOOL_NAME,
                description=(
                    "互动图工具。明确要求才调用，自动发图并按需@目标。"
                    f"动作/条件：{rules_summary}。普通闲聊或问答勿用。"
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "action_name": {
                            "type": "string",
                            "description": f"要执行的动作名，优先选：{actions_list_str}",
                        },
                        "target_qq": {
                            "type": "string",
                            "description": "被 @ 的目标成员用户 ID（如 `qq:user:123456` 或纯数字，从身份卡/历史记录中提取；不确定时可填对方昵称或留空）",
                        },
                        "comment": {
                            "type": "string",
                            "description": "可选，发在表情包前的一句极简口语吐槽（不超过 18 字；只想直接甩表情包时留空）",
                        },
                    },
                    "required": ["action_name"],
                },
            )
        ]

    def supports_ai_tool(self, func_name: str) -> bool:
        return func_name == AI_ACTION_TOOL_NAME

    def _resolve_target_uids(self, raw_target: Any, ctx: ActionContext) -> list[UserId]:
        if ctx.is_private:
            return []
        resolver = ctx.resolve_nickname_to_user_id or ctx.resolve_nickname_to_qq
        if raw_target is not None:
            raw_str = str(raw_target).strip()
            if raw_str.startswith("@"):
                raw_str = raw_str[1:].strip()
            if raw_str and (":" in raw_str or raw_str.isdigit()):
                uid = normalize_user_id(raw_str, default_platform=ctx.platform)
                if uid and uid != ctx.self_id:
                    return [uid]
            elif raw_str and resolver is not None:
                resolved = resolver(ctx.session_id, raw_str)
                if resolved is not None:
                    norm_res = normalize_user_id(resolved, default_platform=ctx.platform)
                    if norm_res and norm_res != ctx.self_id:
                        return [norm_res]
        return [uid for uid in dict.fromkeys(ctx.at_user_ids) if uid != ctx.self_id]

    async def execute_ai_tool(
        self,
        func_name: str,
        args: dict[str, Any],
        ctx: ActionContext,
        *,
        fallback_text: str = "",
    ) -> dict[str, Any]:
        if func_name != AI_ACTION_TOOL_NAME:
            return {"ok": False, "error": f"不支持的函数: {func_name}"}

        action_name = str(args.get("action_name") or "").strip()
        rule, matched_kw = self.rule_manager.find_rule(action_name)
        sticker_ref = rule.sticker_ref if rule is not None else action_name
        sticker_path = self.stickers.pick_sticker(sticker_ref)
        if sticker_path is None:
            logger.warning("AI 互动工具 %s 未找到动作 %r 对应的表情包", func_name, action_name)
            return {"ok": False, "error": f"未找到动作「{action_name}」对应的表情包"}

        target_at_uids = self._resolve_target_uids(args.get("target_qq"), ctx)
        comment = str(args.get("comment") or "").strip() or fallback_text.strip()

        sent_ok = await self._send_action(
            ctx=ctx,
            sticker_path=sticker_path,
            action_label=matched_kw or action_name,
            comment=comment,
            target_at_uids=target_at_uids,
        )
        return {
            "ok": sent_ok,
            "action": matched_kw or action_name,
            "sticker": sticker_path.name,
            "target_at_uids": target_at_uids,
            "comment": comment,
        }

    async def _send_action(
        self,
        *,
        ctx: ActionContext,
        sticker_path: Path,
        action_label: str,
        comment: str,
        target_at_uids: Sequence[UserId],
    ) -> bool:
        if ctx.is_muted is not None and ctx.is_muted(ctx.session_id):
            return False

        sent_msg_id: ExternalMessageId | None = None
        if comment and ctx.send_text is not None:
            sent_msg_id = await ctx.send_text(
                target_id=ctx.target_id,
                text=comment,
                is_private=ctx.is_private,
                reply_message_id=None,
            )
            await asyncio.sleep(random.uniform(*_ACTION_COMMENT_DELAY_RANGE))

        if ctx.send_image is None:
            return False
        img_msg_id = await ctx.send_image(
            target_id=ctx.target_id,
            image_path=sticker_path,
            is_private=ctx.is_private,
            at_user_ids=target_at_uids,
        )
        sent_msg_id = sent_msg_id or img_msg_id
        if sent_msg_id is None:
            return False

        if ctx.record_reply_sent is not None:
            ctx.record_reply_sent(ctx.session_id, True)

        saved_text = comment or (
            f"（@了群友并发动了「{action_label}」表情包）"
            if target_at_uids
            else "（发了一张表情包）"
        )
        if ctx.save_assistant_message is not None:
            ctx.save_assistant_message(ctx.session_id, sent_msg_id, ctx.self_id, saved_text)

        logger.info(
            "[%s] 自然语言互动工具: 「%s」%s -> %s",
            ctx.session_id,
            action_label,
            f" @{list(target_at_uids)}" if target_at_uids else "",
            sticker_path.name,
        )
        return True
