"""独立 CLI：B 站独立小号 Web 二维码扫码登录，凭证原子写入 runtime/bili_credentials.json。

用法（在 ChatRobot 目录下）：
    python tools/bili_login.py
    python tools/bili_login.py --output runtime/bili_credentials.json
"""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path
import sys

import httpx

_CHATROBOT_ROOT = Path(__file__).resolve().parent.parent
_SRC_DIR = _CHATROBOT_ROOT / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from integrations.bilibili.auth import BiliAuthManager  # noqa: E402


def _render_qr_terminal(url: str) -> None:
    """若本机安装了 qrcode 库则在终端打印 ASCII 二维码，否则打印扫码链接。"""
    try:
        import qrcode  # type: ignore[import-not-found]

        qr = qrcode.QRCode(border=1)
        qr.add_data(url)
        qr.make(fit=True)
        qr.print_ascii(invert=True)
    except Exception:
        print("\n[提示] 未安装 `qrcode` 库，可将以下链接转为二维码或直接在手机 B 站中打开确认：")
        print(f"  {url}\n")


async def run_qr_login(output_path: Path, *, poll_interval: float = 2.0, timeout_sec: float = 180.0) -> int:
    auth = BiliAuthManager(output_path)
    print(f"=== B 站独立小号扫码登录（方式 A）===\n凭证输出路径：{output_path}")
    print("提示：请务必使用 B 站独立小号扫码，避免影响主号！\n")

    async with httpx.AsyncClient(timeout=15.0) as client:
        qrcode_key, scan_url = await auth.generate_qrcode(client)
        _render_qr_terminal(scan_url)
        print("等待手机 B 站小号扫码确认（按 Ctrl+C 取消）...")

        elapsed = 0.0
        last_code: int | None = None
        while elapsed < timeout_sec:
            res = await auth.poll_qrcode(client, qrcode_key)
            code = int(res["code"])
            if code != last_code:
                if code == 86101:
                    print("  -> 未扫码，请使用手机 B 站扫码...")
                elif code == 86090:
                    print("  -> 已扫码，请在手机端点击「确认登录」...")
                last_code = code

            if code == 0 and res.get("credentials") is not None:
                creds = res["credentials"]
                auth.save_credentials(creds)
                print(
                    f"\n[成功] 登录完成！DedeUserID={creds.dede_user_id}，"
                    f"凭证已原子写入 {output_path}（已加入 .gitignore，不会提交到 Git）。"
                )
                return 0
            if code == 86038:
                print("\n[过期] 二维码已失效，请重新运行本脚本。")
                return 2

            await asyncio.sleep(poll_interval)
            elapsed += poll_interval

    print("\n[超时] 等待扫码超时，请重新运行本脚本。")
    return 3


def main() -> int:
    parser = argparse.ArgumentParser(description="B 站独立小号 Web 二维码扫码登录工具")
    parser.add_argument(
        "--output",
        type=Path,
        default=_CHATROBOT_ROOT / "runtime" / "bili_credentials.json",
        help="凭证 JSON 输出路径（默认 runtime/bili_credentials.json）",
    )
    args = parser.parse_args()
    try:
        return asyncio.run(run_qr_login(args.output))
    except KeyboardInterrupt:
        print("\n已取消登录。")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
