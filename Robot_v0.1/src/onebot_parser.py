"""OneBot v11 消息事件解析、时间格式化与多模态图片/动图预处理模块。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from PIL import Image, ImageSequence

if TYPE_CHECKING:
    import httpx

logger = logging.getLogger(__name__)

MAX_IMAGE_BYTES = 10 * 1024 * 1024  # 10 MB
MAX_IMAGE_EDGE = 1024

_CQ_IMAGE_URL_RE = re.compile(r"\[CQ:image,[^\]]*url=([^,\]]+)")
_CQ_AT_RE = re.compile(r"\[CQ:at,qq=(\d+)")
_CQ_REPLY_RE = re.compile(r"\[CQ:reply,id=(-?\d+)")
_CQ_TAG_RE = re.compile(r"\[CQ:[^\]]+\]")
_WEEKDAYS_ZH = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")


@dataclass
class PreparedImage:
    data: bytes
    mime_type: str = "image/jpeg"
    source_url: str = ""
    sha256: str = ""


@dataclass
class ParsedGroupMessage:
    group_id: int
    user_id: int
    self_id: int
    message_id: int | None
    nickname: str
    text: str
    display_content: str
    image_urls: list[str] = field(default_factory=list)
    at_user_ids: list[int] = field(default_factory=list)
    is_at_bot: bool = False
    reply_message_id: int | None = None
    created_at: int = field(default_factory=lambda: int(time.time()))


@dataclass
class ParsedPrivateMessage:
    user_id: int
    self_id: int
    message_id: int | None
    nickname: str
    text: str
    display_content: str
    image_urls: list[str] = field(default_factory=list)
    reply_message_id: int | None = None
    created_at: int = field(default_factory=lambda: int(time.time()))

    @property
    def session_id(self) -> int:
        """私聊在 Memory.db 中使用负数会话 ID，与正数群号彻底隔离。"""
        return -self.user_id


def format_timestamp(ts: int) -> str:
    return datetime.fromtimestamp(ts).strftime("%m-%d %H:%M")


def format_current_time(ts: int | None = None) -> str:
    """格式化当前本地时间（含年月日、星期、时段与时分），供大模型感知时间。"""
    dt = datetime.fromtimestamp(ts) if ts is not None else datetime.now()
    hour = dt.hour
    if hour < 5:
        period = "凌晨"
    elif hour < 8:
        period = "早上"
    elif hour < 11:
        period = "上午"
    elif hour < 13:
        period = "中午"
    elif hour < 18:
        period = "下午"
    elif hour < 20:
        period = "傍晚"
    elif hour < 23:
        period = "晚上"
    else:
        period = "深夜"
    return dt.strftime(f"%Y-%m-%d {_WEEKDAYS_ZH[dt.weekday()]} {period} %H:%M")


def parse_segments(
    segments: Any,
    self_id: int,
    raw_message: str = "",
) -> tuple[str, str, list[str], list[int], bool, int | None]:
    """解析 OneBot v11 消息段（兼容数组格式与 CQ 码字符串格式）。

    Returns:
        (plain_text, display_content, image_urls, at_user_ids, is_at_bot, reply_message_id)
    """
    text_parts: list[str] = []
    display_parts: list[str] = []
    image_urls: list[str] = []
    at_user_ids: list[int] = []
    is_at_bot = False
    reply_message_id: int | None = None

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
                rid = str(data.get("id", ""))
                if rid.lstrip("-").isdigit():
                    reply_message_id = int(rid)

            elif seg_type == "image":
                url = str(data.get("url") or "")
                if not url:
                    file_val = str(data.get("file") or "")
                    if file_val.startswith(("http://", "https://")):
                        url = file_val
                if url:
                    image_urls.append(url)
                summary = str(data.get("summary") or "").strip()
                tag = summary if summary else "[图片/表情包]"
                display_parts.append(tag)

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
            reply_message_id = int(reply_match.group(1))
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
    message_id = int(raw_msg_id) if raw_msg_id is not None else None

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
    message_id = int(raw_msg_id) if raw_msg_id is not None else None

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


def _to_rgb_white_bg(img: Image.Image) -> Image.Image:
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[3])
        return bg.convert("RGB")
    return img.convert("RGB")


def _process_image_sync(raw_bytes: bytes) -> bytes:
    """将图片或动图表情包转为适合大模型识别的紧凑 JPEG。

    - 透明底 PNG/WebP 会合成白底，避免发黑。
    - 动态 GIF/WebP 最多抽取 3 帧（首/中/尾）横向拼接，保留动图梗的语义。
    """
    with Image.open(io.BytesIO(raw_bytes)) as img:
        is_animated = getattr(img, "is_animated", False) and getattr(img, "n_frames", 1) > 1

        if is_animated:
            total_frames = img.n_frames
            indices = sorted({0, total_frames // 2, total_frames - 1})
            frames: list[Image.Image] = []
            for idx, frame in enumerate(ImageSequence.Iterator(img)):
                if idx in indices:
                    rgb = _to_rgb_white_bg(frame)
                    rgb.thumbnail((512, 512))
                    frames.append(rgb)
            if not frames:
                final_img = _to_rgb_white_bg(img)
            elif len(frames) == 1:
                final_img = frames[0]
            else:
                total_w = sum(f.width for f in frames)
                max_h = max(f.height for f in frames)
                canvas = Image.new("RGB", (total_w, max_h), (255, 255, 255))
                offset_x = 0
                for f in frames:
                    canvas.paste(f, (offset_x, (max_h - f.height) // 2))
                    offset_x += f.width
                final_img = canvas
        else:
            final_img = _to_rgb_white_bg(img)
            final_img.thumbnail((MAX_IMAGE_EDGE, MAX_IMAGE_EDGE))

        out = io.BytesIO()
        final_img.save(out, format="JPEG", quality=85, optimize=True)
        return out.getvalue()


async def download_and_prepare_image(
    url: str,
    http_client: httpx.AsyncClient,
) -> PreparedImage | None:
    """异步下载并预处理单张图片/表情包。"""
    try:
        resp = await http_client.get(url, follow_redirects=True, timeout=15.0)
        resp.raise_for_status()
        if len(resp.content) > MAX_IMAGE_BYTES:
            logger.warning("图片体积过大 (%d bytes)，跳过: %s", len(resp.content), url)
            return None
        processed = await asyncio.to_thread(_process_image_sync, resp.content)
        digest = hashlib.sha256(processed).hexdigest()
        return PreparedImage(
            data=processed,
            mime_type="image/jpeg",
            source_url=url,
            sha256=digest,
        )
    except Exception as exc:
        logger.warning("下载或处理图片失败 (%s): %s", url, exc)
        return None


async def download_and_prepare_images(
    urls: list[str],
    http_client: httpx.AsyncClient,
    max_count: int = 3,
) -> list[PreparedImage]:
    """批量下载并预处理最多 max_count 张图片（自动去重）。"""
    unique_urls: list[str] = []
    for u in urls:
        if u and u not in unique_urls:
            unique_urls.append(u)
        if len(unique_urls) >= max_count:
            break
    if not unique_urls:
        return []
    results = await asyncio.gather(
        *(download_and_prepare_image(u, http_client) for u in unique_urls)
    )
    return [img for img in results if img is not None]


def encode_file_to_base64(path: Path) -> str:
    """将本地表情包文件读取为纯 Base64 字符串（供 NapCat OneBot v11 image 段发送）。"""
    return base64.b64encode(path.read_bytes()).decode("ascii")
