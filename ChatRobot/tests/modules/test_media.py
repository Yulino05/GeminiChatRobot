"""图片透明底转码、GIF 动图抽帧拼接与文件 Base64 编码单元测试。"""

from __future__ import annotations

import asyncio
import io
import ssl
import tempfile
import unittest
from collections.abc import Callable
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any, cast

import httpcore
import httpx
from PIL import Image

import tests  # noqa: F401
from core.media import (
    MAX_IMAGE_BYTES,
    PreparedImage,
    _process_image_with_meta_sync,
    download_and_prepare_image,
)
from core.pacing import _process_image_sync, encode_file_to_base64


class _RecordingStream(httpcore.AsyncNetworkStream):
    def __init__(
        self,
        raw_response: bytes,
        *,
        on_tls: Callable[[str | None], None],
    ) -> None:
        self._raw = raw_response
        self._offset = 0
        self._on_tls = on_tls

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        del timeout
        if self._offset >= len(self._raw):
            return b""
        end = min(len(self._raw), self._offset + max(1, max_bytes))
        chunk = self._raw[self._offset : end]
        self._offset = end
        return chunk

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        del buffer, timeout

    async def aclose(self) -> None:
        return None

    async def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.AsyncNetworkStream:
        del ssl_context, timeout
        self._on_tls(server_hostname)
        return self

    def get_extra_info(self, info: str) -> Any:
        del info
        return None


class _RecordingBackend(httpcore.AsyncNetworkBackend):
    def __init__(self, responses: list[bytes]) -> None:
        self._responses = list(responses)
        self.tcp_targets: list[tuple[str, int]] = []
        self.tls_hostnames: list[str | None] = []

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        del timeout, local_address, socket_options
        self.tcp_targets.append((host, port))
        return _RecordingStream(self._responses.pop(0), on_tls=self.tls_hostnames.append)

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        del path, timeout, socket_options
        raise AssertionError("不应调用 connect_unix_socket")

    async def sleep(self, seconds: float) -> None:
        del seconds
        return None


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

        payload_by_url = {
            "https://example.test/static.png": _make_static_png_bytes(),
            "https://example.test/anim.gif": _make_animated_gif_bytes(),
        }

        def _handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=payload_by_url[str(request.url)])

        async def _run() -> tuple[PreparedImage | None, PreparedImage | None]:
            async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
                static_prepared = await download_and_prepare_image(
                    "https://example.test/static.png",
                    client,
                    resolver=lambda _h, _p: ["93.184.216.34"],
                )
                anim_prepared = await download_and_prepare_image(
                    "https://example.test/anim.gif",
                    client,
                    resolver=lambda _h, _p: ["93.184.216.34"],
                )
                return static_prepared, anim_prepared

        static_prepared, anim_prepared = asyncio.run(_run())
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

    def test_download_and_prepare_image_blocks_ssrf_redirects_oversize_and_pins_ip(self) -> None:
        png_bytes = _make_static_png_bytes()

        def _handler(request: httpx.Request) -> httpx.Response:
            url_str = str(request.url)
            if url_str.endswith("/redirect-private"):
                return httpx.Response(302, headers={"Location": "http://127.0.0.1/secret.png"})
            if url_str.endswith("/oversize"):
                return httpx.Response(
                    200,
                    headers={"Content-Length": str(MAX_IMAGE_BYTES + 1)},
                    content=b"x",
                )
            return httpx.Response(200, content=png_bytes)

        async def _run() -> None:
            async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
                # 1) 直接拦截内网与非法 scheme
                self.assertIsNone(
                    await download_and_prepare_image("http://127.0.0.1/a.png", client)
                )
                self.assertIsNone(await download_and_prepare_image("file:///etc/passwd", client))
                # 2) 302 重定向到私网 IP 拦截
                self.assertIsNone(
                    await download_and_prepare_image(
                        "https://img.example/redirect-private",
                        client,
                        resolver=lambda _h, _p: ["93.184.216.34"],
                    )
                )
                # 3) 超大响应体拦截
                self.assertIsNone(
                    await download_and_prepare_image(
                        "https://img.example/oversize",
                        client,
                        resolver=lambda _h, _p: ["93.184.216.34"],
                    )
                )

            # 4) 经可观测 fake AsyncNetworkBackend 验证真实 connect_tcp 钉死到已校验公网 IP
            raw_http = (
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: image/png\r\n"
                + f"Content-Length: {len(png_bytes)}\r\n\r\n".encode("ascii")
                + png_bytes
            )
            backend = _RecordingBackend([raw_http])
            prepared = await download_and_prepare_image(
                "https://cdn.example/pic.png",
                http_client=None,
                resolver=lambda _h, _p: ["93.184.216.34"],
                network_backend=backend,
            )
            self.assertIsNotNone(prepared)
            self.assertEqual(backend.tcp_targets, [("93.184.216.34", 443)])
            self.assertEqual(backend.tls_hostnames, ["cdn.example"])

        asyncio.run(_run())

    def test_encode_file_to_base64(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            img_path = Path(tmpdir) / "sample.png"
            Image.new("RGB", (32, 32), (120, 180, 240)).save(img_path, format="PNG")
            b64 = encode_file_to_base64(img_path)
            self.assertGreater(len(b64), 20)


if __name__ == "__main__":
    unittest.main()
