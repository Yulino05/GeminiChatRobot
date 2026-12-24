"""图片透明底转码、GIF 动图抽帧拼接与文件 Base64 编码单元测试。"""

from __future__ import annotations

import io
from pathlib import Path
import tempfile
import unittest

from PIL import Image

import tests  # noqa: F401
from core.pacing import _process_image_sync, encode_file_to_base64


class TestMediaProcessing(unittest.TestCase):
    def test_transparent_png_to_rgb_jpeg(self) -> None:
        png_buf = io.BytesIO()
        Image.new("RGBA", (300, 300), (255, 100, 100, 128)).save(png_buf, format="PNG")
        out_png = _process_image_sync(png_buf.getvalue())
        with Image.open(io.BytesIO(out_png)) as result_img:
            self.assertEqual(result_img.format, "JPEG")
            self.assertEqual(result_img.mode, "RGB")

    def test_animated_gif_three_frame_horizontal_stitch(self) -> None:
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
        out_gif = _process_image_sync(gif_buf.getvalue())
        with Image.open(io.BytesIO(out_gif)) as stitched:
            self.assertEqual(stitched.format, "JPEG")
            self.assertEqual((stitched.width, stitched.height), (300, 80))

    def test_encode_file_to_base64(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            img_path = Path(tmpdir) / "sample.png"
            Image.new("RGB", (32, 32), (120, 180, 240)).save(img_path, format="PNG")
            b64 = encode_file_to_base64(img_path)
            self.assertGreater(len(b64), 20)


if __name__ == "__main__":
    unittest.main()
