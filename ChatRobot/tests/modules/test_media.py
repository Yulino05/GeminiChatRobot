"""图片透明底转码、GIF 动图抽帧拼接与文件 Base64 编码单元测试。"""

from __future__ import annotations

import asyncio
import io
import tempfile
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any, cast

from PIL import Image

import tests  # noqa: F401
from core.media import (
    PreparedImage,
    _process_image_with_meta_sync,
    download_and_prepare_image,
)
from core.pacing import _process_image_sync, encode_file_to_base64


class _FakeHttpResponse:
    def __init__(self, content: bytes) -> None:
        self.content = content

    def raise_for_status(self) -> None:
        return None


class _FakeAsyncHttpClient:
    def __init__(self, payload_by_url: dict[str, bytes]) -> None:
        self._payload_by_url = payload_by_url

    async def get(self, url: str, **_kwargs: Any) -> _FakeHttpResponse:
        return _FakeHttpResponse(self._payload_by_url[url])


def _make_static_png_bytes() -> bytes:
    png_buf = io.BytesIO()
    Image.new("RGBA", (300, 300), (255, 100, 100, 128)).save(png_buf, format="PNG")
    return png_buf.getvalue()


def _make_animated_gif_bytes() -> bytes:
    gif_frames = [
        Image.new("RGB", (100, 80), color)
        for color in [(255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 0), (0, 255, 255)]
    ]
    gif_buf = io.BytesIO()
    gif_frames[0].save(
        gif_buf,
        format="GIF",
        save_all=True,
        append_images=gif_frames[1:],
        duration=100,
        loop=0,
    )
    return gif_buf.getvalue()


class TestMediaProcessing(unittest.TestCase):
    def test_transparent_png_to_rgb_jpeg(self) -> None:
        raw_png = _make_static_png_bytes()
        out_png = _process_image_sync(raw_png)
        out_png_meta, is_animated = _process_image_with_meta_sync(raw_png)
        self.assertFalse(is_animated)
        self.assertEqual(out_png, out_png_meta)
        with Image.open(io.BytesIO(out_png)) as result_img:
            self.assertEqual(result_img.format, "JPEG")
            self.assertEqual(result_img.mode, "RGB")

    def test_animated_gif_three_frame_horizontal_stitch(self) -> None:
        raw_gif = _make_animated_gif_bytes()
        out_gif = _process_image_sync(raw_gif)
        out_gif_meta, is_animated = _process_image_with_meta_sync(raw_gif)
        self.assertTrue(is_animated)
        self.assertEqual(out_gif, out_gif_meta)
        with Image.open(io.BytesIO(out_gif)) as stitched:
            self.assertEqual(stitched.format, "JPEG")
            self.assertEqual((stitched.width, stitched.height), (300, 80))

    def test_single_frame_gif_is_not_marked_animated(self) -> None:
        gif_buf = io.BytesIO()
        Image.new("RGB", (64, 64), (10, 20, 30)).save(gif_buf, format="GIF")
        _, is_animated = _process_image_with_meta_sync(gif_buf.getvalue())
        self.assertFalse(is_animated)

    def test_prepared_image_is_animated_default_and_download_population(self) -> None:
        default_img = PreparedImage(data=b"abc")
        self.assertFalse(default_img.is_animated)
        with self.assertRaises(FrozenInstanceError):
            cast(Any, default_img).is_animated = True

        fake_client = _FakeAsyncHttpClient(
            {
                "https://example.test/static.png": _make_static_png_bytes(),
                "https://example.test/anim.gif": _make_animated_gif_bytes(),
            }
        )
        static_prepared = asyncio.run(
            download_and_prepare_image("https://example.test/static.png", cast(Any, fake_client))
        )
        anim_prepared = asyncio.run(
            download_and_prepare_image("https://example.test/anim.gif", cast(Any, fake_client))
        )
        self.assertIsNotNone(static_prepared)
        self.assertIsNotNone(anim_prepared)
        assert static_prepared is not None
        assert anim_prepared is not None
        self.assertFalse(static_prepared.is_animated)
        self.assertTrue(anim_prepared.is_animated)
        self.assertEqual(static_prepared.mime_type, "image/jpeg")
        self.assertEqual(anim_prepared.mime_type, "image/jpeg")
        self.assertTrue(bool(static_prepared.sha256))
        self.assertTrue(bool(anim_prepared.sha256))

    def test_encode_file_to_base64(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            img_path = Path(tmpdir) / "sample.png"
            Image.new("RGB", (32, 32), (120, 180, 240)).save(img_path, format="PNG")
            b64 = encode_file_to_base64(img_path)
            self.assertGreater(len(b64), 20)


if __name__ == "__main__":
    unittest.main()
