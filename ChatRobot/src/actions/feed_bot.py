"""自然语言投喂工具（基于 Gemini Function Calling 与本地 0 Token 饱食度状态机）。"""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Callable
from pathlib import Path
from typing import Any

from google.genai import types

from actions.base import ActionContext, ActionTool
from core.content_assets import FoodLexiconManager, StickerManager
from core.identifiers import ExternalMessageId

logger = logging.getLogger(__name__)

# 暴露给 Gemini Function Calling 的投喂工具函数名
AI_FEED_TOOL_NAME: str = "feed_bot"
_FEED_STICKER_DELAY_RANGE: tuple[float, float] = (0.3, 0.65)

# 不同投喂反馈对应的优先表情包候选标签
_STICKER_CANDIDATES_STUFFED: tuple[str, ...] = ("达咩拒绝", "摆烂融化", "困了晚安")
_STICKER_CANDIDATES_DISLIKE: tuple[str, ...] = ("嫌弃yue了", "摆烂融化", "委屈")
_STICKER_CANDIDATES_FULL: tuple[str, ...] = ("贴贴幸福", "嘿嘿开心", "元气招手")
_STICKER_CANDIDATES_NORMAL: tuple[str, ...] = ("馋哭想吃", "贴贴幸福", "嘿嘿开心")


class FeedBotAction(ActionTool):
    """响应自然语言明确投喂/请吃东西，更新全局饱食度并附带匹配情绪的表情包。"""

    name = "feed_bot_ai"

    def __init__(
        self,
        *,
        foods: FoodLexiconManager,
        stickers: StickerManager,
        is_enabled: Callable[[], bool] | None = None,
    ) -> None:
        self.foods = foods
        self.stickers = stickers
        self._is_enabled = is_enabled

    def _enabled(self) -> bool:
        return True if self._is_enabled is None else bool(self._is_enabled())

    def get_ai_tool_declarations(self) -> list[types.FunctionDeclaration]:
        if not self._enabled():
            return []
        return [
            types.FunctionDeclaration(
                name=AI_FEED_TOOL_NAME,
                description=(
                    "自然语言投喂工具。仅当用户用自然语言明确给你喂食、请你吃或喝某样东西时调用"
                    "（例如「给你小鱼干」「请暮暮喝奶茶」「喂你吃草莓蛋糕」）。"
                    "普通闲聊美食、询问你喜欢吃什么、讨论饭店或未明确投喂时严禁调用。"
                ),
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "food_name": types.Schema(
                            type=types.Type.STRING,
                            description="用户明确投喂的食物或饮品名称（例如：小鱼干、奶茶、草莓蛋糕）",
                        ),
                        "comment": types.Schema(
                            type=types.Type.STRING,
                            description="可选，收到投喂后用你的人设口吻回复的一句简短吐槽或感谢（不超过 30 字）",
                        ),
                    },
                    required=["food_name"],
                ),
            )
        ]

    def supports_ai_tool(self, func_name: str) -> bool:
        return func_name == AI_FEED_TOOL_NAME

    def _pick_mood_sticker(
        self,
        *,
        accepted: bool,
        mood_delta: float,
        satiety_label: str,
    ) -> Path | None:
        if not accepted:
            candidates = _STICKER_CANDIDATES_STUFFED
        elif mood_delta < 0:
            candidates = _STICKER_CANDIDATES_DISLIKE
        elif satiety_label in {"吃饱了", "吃撑了"}:
            candidates = _STICKER_CANDIDATES_FULL
        else:
            candidates = _STICKER_CANDIDATES_NORMAL

        for label in candidates:
            path = self.stickers.pick_sticker(label)
            if path is not None:
                return path
        return None

    async def execute_ai_tool(
        self,
        func_name: str,
        args: dict[str, Any],
        ctx: ActionContext,
        *,
        fallback_text: str = "",
    ) -> dict[str, Any]:
        if func_name != AI_FEED_TOOL_NAME:
            return {"ok": False, "error": f"不支持的函数: {func_name}"}
        if not self._enabled():
            return {"ok": False, "error": "饱食度模块未启用"}
        if ctx.is_muted is not None and ctx.is_muted(ctx.session_id):
            return {"ok": False, "error": "当前会话已静音"}
        if ctx.feed_bot is None:
            return {"ok": False, "error": "未注入投喂回调"}

        raw_food = str(args.get("food_name") or "").strip()
        if not raw_food:
            return {"ok": False, "error": "缺少食物名称"}

        feed_res = ctx.feed_bot(raw_food, ctx.session_id)
        if not isinstance(feed_res, dict):
            return {"ok": False, "error": "投喂回调返回格式无效"}

        accepted = bool(feed_res.get("accepted"))
        rejected_reason = str(feed_res.get("rejected_reason") or "")
        food_name = str(feed_res.get("food_name") or raw_food).strip()
        satiety_after = float(feed_res.get("satiety_after", 0.0))
        satiety_label = str(feed_res.get("satiety_label") or "")
        mood_delta = float(feed_res.get("mood_delta", 0.0))
        reaction = str(feed_res.get("reaction") or "").strip()

        raw_comment = str(args.get("comment") or "").strip()
        if not accepted and rejected_reason == "stuffed":
            reply_text = f"呜呜真的吃撑啦，肚子已经装不下「{food_name}」了喵，歇会儿再吃吧~"
        elif not accepted:
            return {"ok": False, "error": rejected_reason or "投喂未接受"}
        else:
            reply_text = (
                raw_comment
                or fallback_text.strip()
                or reaction
                or f"啊呜一口吃掉「{food_name}」啦喵~"
            )

        sticker_path = self._pick_mood_sticker(
            accepted=accepted,
            mood_delta=mood_delta,
            satiety_label=satiety_label,
        )

        sent_msg_id: ExternalMessageId | None = None
        if reply_text and ctx.send_text is not None:
            sent_msg_id = await ctx.send_text(
                target_id=ctx.target_id,
                text=reply_text,
                is_private=ctx.is_private,
                reply_message_id=None,
            )

        if sticker_path is not None and ctx.send_image is not None:
            if sent_msg_id is not None:
                await asyncio.sleep(random.uniform(*_FEED_STICKER_DELAY_RANGE))
            img_msg_id = await ctx.send_image(
                target_id=ctx.target_id,
                image_path=sticker_path,
                is_private=ctx.is_private,
                at_user_ids=(),
            )
            sent_msg_id = sent_msg_id or img_msg_id

        if sent_msg_id is None and ctx.send_text is not None:
            return {"ok": False, "error": "发送投喂回复失败"}

        if ctx.record_reply_sent is not None:
            ctx.record_reply_sent(ctx.session_id, True)
        if ctx.save_assistant_message is not None:
            ctx.save_assistant_message(ctx.session_id, sent_msg_id, ctx.self_id, reply_text)

        logger.info(
            "[%s] 自然语言投喂工具: 「%s」 accepted=%s satiety=%.1f(%s) sticker=%s",
            ctx.session_id,
            food_name,
            accepted,
            satiety_after,
            satiety_label,
            sticker_path.name if sticker_path is not None else "none",
        )
        return {
            "ok": True,
            "accepted": accepted,
            "rejected_reason": rejected_reason,
            "food_name": food_name,
            "satiety_after": satiety_after,
            "satiety_label": satiety_label,
            "reply_text": reply_text,
            "sticker": sticker_path.name if sticker_path is not None else "",
        }
