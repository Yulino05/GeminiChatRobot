"""全平台共用媒体与时间工具：本地时间格式化、图片透明底转码、GIF 动图抽帧拼接与 Base64 编码。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import logging
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from PIL import Image, ImageSequence

if TYPE_CHECKING:
    import httpx

logger = logging.getLogger(__name__)

# === 图片预处理与时间格式化常数 ===
# 单张下载图片允许的最大体积（10 MB），超过则跳过以防内存暴涨
MAX_IMAGE_BYTES: int = 10 * 1024 * 1024
# 静态图片送入大模型前的最长边缩放像素上限
MAX_IMAGE_EDGE: int = 1024
# 动图抽帧拼接时单帧的最大边长（像素），平衡清晰度与 Token 消耗
_ANIMATED_FRAME_MAX_EDGE: int = 512
# 静态/拼接图压缩为 JPEG 时的画质参数（0-100）
_JPEG_QUALITY: int = 85
# 单张图片 HTTP 下载超时时间（秒）
_IMAGE_DOWNLOAD_TIMEOUT_SECONDS: float = 15.0
# 中文星期映射表（索引 0 对应 datetime.weekday() 的周一）
_WEEKDAYS_ZH: tuple[str, ...] = (
    "星期一",
    "星期二",
    "星期三",
    "星期四",
    "星期五",
    "星期六",
    "星期日",
)


@dataclass(frozen=True)
class PreparedImage:
    data: bytes
    mime_type: str = "image/jpeg"
    source_url: str = ""
    sha256: str = ""
    is_animated: bool = False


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


def _to_rgb_white_bg(img: Image.Image) -> Image.Image:
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[3])
        return bg.convert("RGB")
    return img.convert("RGB")


def _process_image_with_meta_sync(raw_bytes: bytes) -> tuple[bytes, bool]:
    """将图片或动图表情包转为紧凑 JPEG，并返回 ``(jpeg_bytes, is_animated)``。

    - 透明底 PNG/WebP 会合成白底，避免发黑。
    - 动态 GIF/WebP 最多抽取 3 帧（首/中/尾）横向拼接，同时显式保留原始动图标记。
    """
    with Image.open(io.BytesIO(raw_bytes)) as img:
        total_frames = int(getattr(img, "n_frames", 1))
        is_animated = bool(getattr(img, "is_animated", False)) and total_frames > 1

        if is_animated:
            indices = sorted({0, total_frames // 2, total_frames - 1})
            frames: list[Image.Image] = []
            for idx, frame in enumerate(ImageSequence.Iterator(img)):
                if idx in indices:
                    rgb = _to_rgb_white_bg(frame)
                    rgb.thumbnail((_ANIMATED_FRAME_MAX_EDGE, _ANIMATED_FRAME_MAX_EDGE))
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
        final_img.save(out, format="JPEG", quality=_JPEG_QUALITY, optimize=True)
        return out.getvalue(), is_animated


def _process_image_sync(raw_bytes: bytes) -> bytes:
    """将图片或动图表情包转为适合大模型识别的紧凑 JPEG（向后兼容仅返回字节流）。"""
    return _process_image_with_meta_sync(raw_bytes)[0]


async def download_and_prepare_image(
    url: str,
    http_client: httpx.AsyncClient,
) -> PreparedImage | None:
    """异步下载并预处理单张图片或动图表情包。

    Args:
        url: 远端图片 URL。
        http_client: 复用的异步 HTTP 客户端。

    Returns:
        预处理后的 `PreparedImage`；超限或下载失败时返回 `None`。
    """
    try:
        resp = await http_client.get(
            url,
            follow_redirects=True,
            timeout=_IMAGE_DOWNLOAD_TIMEOUT_SECONDS,
        )
        resp.raise_for_status()
        if len(resp.content) > MAX_IMAGE_BYTES:
            logger.warning("图片体积过大 (%d bytes)，跳过: %s", len(resp.content), url)
            return None
        processed, is_animated = await asyncio.to_thread(
            _process_image_with_meta_sync, resp.content
        )
        digest = hashlib.sha256(processed).hexdigest()
        return PreparedImage(
            data=processed,
            mime_type="image/jpeg",
            source_url=url,
            sha256=digest,
            is_animated=is_animated,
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
    """将本地图片/表情包文件编码为纯 Base64 字符串。"""
    return base64.b64encode(path.read_bytes()).decode("ascii")
