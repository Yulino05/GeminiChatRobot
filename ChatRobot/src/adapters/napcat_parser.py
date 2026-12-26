"""QQ NapCat OneBot v11 消息事件解析器（兼容 Array 消息段与 CQ 码字符串）。"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any

from core.identifiers import (
    ExternalMessageIdInput,
    SessionId,
    make_session_id,
    make_user_id,
    normalize_external_message_id,
)
from core.protocol import IncomingMessage

# === OneBot v11 CQ 码兼容解析正则常数 ===
# 从旧式 CQ 码字符串中提取图片 URL
_CQ_IMAGE_URL_RE = re.compile(r"\[CQ:image,[^\]]*url=([^,\]]+)")
# 从旧式 CQ 码字符串中提取被 @ 成员的纯数字 QQ 号
_CQ_AT_RE = re.compile(r"\[CQ:at,qq=(\d+)")
# 从旧式 CQ 码字符串中提取被引用原消息的 message_id
_CQ_REPLY_RE = re.compile(r"\[CQ:reply,id=(-?\d+)")
# 剥离全部 `[CQ:...]` 控制标签以还原纯文本正文
_CQ_TAG_RE = re.compile(r"\[CQ:[^\]]+\]")


def _parse_external_id(value: object) -> ExternalMessageIdInput:
    """Keep legacy numeric parser outputs while preserving composite IDs."""
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        return None
    normalized = normalize_external_message_id(value)
    if normalized is None:
        return None
    return int(normalized) if normalized.lstrip("-").isdigit() else normalized


@dataclass
class ParsedGroupMessage:
    group_id: int
    user_id: int
    self_id: int
    message_id: ExternalMessageIdInput
    nickname: str
    text: str
    display_content: str
    image_urls: list[str] = field(default_factory=list)
    at_user_ids: list[int] = field(default_factory=list)
    is_at_bot: bool = False
    reply_message_id: ExternalMessageIdInput = None
    created_at: int = field(default_factory=lambda: int(time.time()))

    @property
    def session_id(self) -> SessionId:
        return make_session_id("qq", self.group_id, is_private=False)

    def to_incoming(self) -> IncomingMessage:
        return IncomingMessage(
            platform="qq",
            session_id=self.session_id,
            target_id=str(self.group_id),
            user_id=make_user_id("qq", self.user_id),
            self_id=make_user_id("qq", self.self_id),
            message_id=self.message_id,
            nickname=self.nickname,
            text=self.text,
            display_content=self.display_content,
            is_private=False,
            image_urls=list(self.image_urls),
            at_user_ids=[make_user_id("qq", uid) for uid in self.at_user_ids],
            is_at_bot=self.is_at_bot,
            reply_message_id=self.reply_message_id,
            created_at=self.created_at,
        )


@dataclass
class ParsedPrivateMessage:
    user_id: int
    self_id: int
    message_id: ExternalMessageIdInput
    nickname: str
    text: str
    display_content: str
    image_urls: list[str] = field(default_factory=list)
    reply_message_id: ExternalMessageIdInput = None
    created_at: int = field(default_factory=lambda: int(time.time()))

    @property
    def session_id(self) -> SessionId:
        """私聊统一使用带平台命名空间的会话键 `qq:dm:<user_id>`。"""
        return make_session_id("qq", self.user_id, is_private=True)

    def to_incoming(self) -> IncomingMessage:
        return IncomingMessage(
            platform="qq",
            session_id=self.session_id,
            target_id=str(self.user_id),
            user_id=make_user_id("qq", self.user_id),
            self_id=make_user_id("qq", self.self_id),
            message_id=self.message_id,
            nickname=self.nickname,
            text=self.text,
            display_content=self.display_content,
            is_private=True,
            image_urls=list(self.image_urls),
            at_user_ids=[],
            is_at_bot=True,
            reply_message_id=self.reply_message_id,
            created_at=self.created_at,
        )


def parse_segments(
    segments: Any,
    self_id: int,
    raw_message: str = "",
) -> tuple[str, str, list[str], list[int], bool, ExternalMessageIdInput]:
    """解析 OneBot v11 消息段（兼容数组格式与 CQ 码字符串格式）。"""
    text_parts: list[str] = []
    display_parts: list[str] = []
    image_urls: list[str] = []
    at_user_ids: list[int] = []
    is_at_bot = False
    reply_message_id: ExternalMessageIdInput = None

    if isinstance(segments, list):
        for seg in segments:
            if not isinstance(seg, dict):
                continue
            seg_type = seg.get("type", "")
            data = seg.get("data") or {}

            if seg_type == "text":
                t = str(data.get("text", ""))
                if t:
                    text_parts.append(t)
                    display_parts.append(t)

            elif seg_type == "at":
                qq_str = str(data.get("qq", ""))
                if qq_str == str(self_id):
                    is_at_bot = True
                elif qq_str.isdigit():
                    uid = int(qq_str)
                    at_user_ids.append(uid)
                    name = data.get("name") or qq_str
                    display_parts.append(f"@{name}")
                elif qq_str == "all":
                    display_parts.append("@全体成员")

            elif seg_type == "reply":
                reply_message_id = _parse_external_id(data.get("id"))

            elif seg_type == "image":
                url = str(data.get("url") or "")
                if not url:
                    file_val = str(data.get("file") or "")
                    if file_val.startswith(("http://", "https://")):
                        url = file_val
                if url:
                    image_urls.append(url)
                summary = str(data.get("summary") or "").strip()
                display_parts.append(summary if summary else "[图片/表情包]")

            elif seg_type == "mface":
                url = str(data.get("url") or "")
                if url:
                    image_urls.append(url)
                summary = str(data.get("summary") or "").strip()
                display_parts.append(summary if summary else "[大表情]")

            elif seg_type == "face":
                display_parts.append("[QQ小黄脸]")
            elif seg_type == "record":
                display_parts.append("[语音消息]")
            elif seg_type == "video":
                display_parts.append("[视频]")
            elif seg_type == "forward":
                display_parts.append("[合并转发聊天记录]")
            elif seg_type == "json":
                display_parts.append("[分享卡片]")
    else:
        raw = str(segments or raw_message or "")
        for match in _CQ_AT_RE.finditer(raw):
            uid = int(match.group(1))
            if uid == self_id:
                is_at_bot = True
            else:
                at_user_ids.append(uid)
        reply_match = _CQ_REPLY_RE.search(raw)
        if reply_match:
            reply_message_id = _parse_external_id(reply_match.group(1))
        for match in _CQ_IMAGE_URL_RE.finditer(raw):
            image_urls.append(match.group(1).replace("&amp;", "&"))
        cleaned = _CQ_TAG_RE.sub("", raw).strip()
        if cleaned:
            text_parts.append(cleaned)
            display_parts.append(cleaned)
        if image_urls:
            display_parts.append("[图片/表情包]")

    plain_text = "".join(text_parts).strip()
    display_content = " ".join(p.strip() for p in display_parts if p.strip()).strip()
    return plain_text, display_content, image_urls, at_user_ids, is_at_bot, reply_message_id


def parse_group_message_event(event: dict[str, Any]) -> ParsedGroupMessage:
    """将 OneBot v11 群消息事件解析为结构化对象。"""
    group_id = int(event["group_id"])
    user_id = int(event["user_id"])
    self_id = int(event.get("self_id", 0))
    raw_msg_id = event.get("message_id")
    message_id = _parse_external_id(raw_msg_id)

    sender = event.get("sender") or {}
    nickname = str(sender.get("card") or sender.get("nickname") or user_id).strip()

    plain_text, display_content, image_urls, at_user_ids, is_at_bot, reply_id = parse_segments(
        event.get("message"),
        self_id=self_id,
        raw_message=str(event.get("raw_message", "")),
    )

    created_at = int(event.get("time") or time.time())
    return ParsedGroupMessage(
        group_id=group_id,
        user_id=user_id,
        self_id=self_id,
        message_id=message_id,
        nickname=nickname,
        text=plain_text,
        display_content=display_content,
        image_urls=image_urls,
        at_user_ids=at_user_ids,
        is_at_bot=is_at_bot,
        reply_message_id=reply_id,
        created_at=created_at,
    )


def parse_private_message_event(event: dict[str, Any]) -> ParsedPrivateMessage:
    """将 OneBot v11 私聊消息事件解析为结构化对象。"""
    user_id = int(event["user_id"])
    self_id = int(event.get("self_id", 0))
    raw_msg_id = event.get("message_id")
    message_id = _parse_external_id(raw_msg_id)

    sender = event.get("sender") or {}
    nickname = str(sender.get("remark") or sender.get("nickname") or user_id).strip()

    plain_text, display_content, image_urls, _, _, reply_id = parse_segments(
        event.get("message"),
        self_id=self_id,
        raw_message=str(event.get("raw_message", "")),
    )

    created_at = int(event.get("time") or time.time())
    return ParsedPrivateMessage(
        user_id=user_id,
        self_id=self_id,
        message_id=message_id,
        nickname=nickname,
        text=plain_text,
        display_content=display_content,
        image_urls=image_urls,
        reply_message_id=reply_id,
        created_at=created_at,
    )
