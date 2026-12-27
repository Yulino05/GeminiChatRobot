"""极其猫本地测试与调试入口（无需登录真实 QQ 即可运行测试套件或交互模拟）。

单元测试与联调用例已按职责拆分至 `ChatRobot/tests/` 目录。

用法（在 ChatRobot 目录下运行）：
  1. 运行全部离线单元与端到端联调测试（无需 API Key、无需 NapCat）：
     python src/test_local.py unit [pattern]
     （等价于 `python -m unittest discover -s tests -v` 或 `pytest`）

  2. 终端模拟群聊（需在 .env 配置 GEMINI_API_KEY，可测人设、本地图片/GIF 识别、/总结）：
     python src/test_local.py chat

  3. 启动本地假 NapCat 服务器（配合另一个终端运行 python src/main.py 做端到端联调）：
     python src/test_local.py mock-napcat [group_id]
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
import unittest
from pathlib import Path
from typing import Any

_TOOLS_DIR = Path(__file__).resolve().parent
_CHATROBOT_ROOT = _TOOLS_DIR.parent
_SRC_DIR = _CHATROBOT_ROOT / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from core.config import BASE_DIR, settings  # noqa: E402
from core.memory import MemoryStore  # noqa: E402
from core.pacing import PreparedImage, _process_image_sync  # noqa: E402


# === 1. 模块化离线单元与端到端测试套件执行入口 ===
def run_unit_tests(pattern: str = "test_*.py", verbosity: int = 2) -> bool:
    """自动发现并执行 `ChatRobot/tests/` 下的模块化测试用例。"""
    tests_dir = BASE_DIR / "tests"
    if str(BASE_DIR) not in sys.path:
        sys.path.insert(0, str(BASE_DIR))

    loader = unittest.TestLoader()
    suite = loader.discover(
        start_dir=str(tests_dir),
        pattern=pattern,
        top_level_dir=str(BASE_DIR),
    )
    runner = unittest.TextTestRunner(verbosity=verbosity)
    result = runner.run(suite)
    if result.wasSuccessful():
        print(f"\n全部 {result.testsRun} 个测试用例通过！")
        return True
    return False


# === 2. 终端交互式模拟群聊（测试 Gemini 人设、本地表情包识别、/总结） ===
async def run_interactive_chat() -> None:
    from core.llm import GeminiLLM

    if not settings.gemini_api_key or settings.gemini_api_key == "your_gemini_api_key_here":
        print("错误：请先在根目录创建 .env 并填入有效的 GEMINI_API_KEY。")
        return

    test_db_path = BASE_DIR / "runtime" / "memory_test.db"
    store = MemoryStore(test_db_path)
    llm = GeminiLLM(settings)
    session_id = "qq:group:100001"

    print("=" * 60)
    print(f"极其猫本地群聊模拟器（测试库: {test_db_path.name}，不影响正式 memory.db）")
    print("使用说明：")
    print("  - 直接输入文字：默认以「测试群友」身份和及其喵对话")
    print("  - 切换发言人：  小明: 晚上吃什么")
    print("  - 仅铺垫群聊（不触发回复）：在最前面加 ~ ，如 ~小红: 我刚下班")
    print("  - 发送本地图片/GIF：/img 图片路径 [附带文字]")
    print("  - 记住群友印象：    /记住 昵称 备注内容")
    print("  - 测试群聊总结：    /总结")
    print("  - 退出：            /exit")
    print("=" * 60)

    try:
        while True:
            raw = (await asyncio.to_thread(input, "\n[群聊输入] > ")).strip()
            if not raw:
                continue
            settings.reload_if_changed()
            if raw in {"/exit", "/quit"}:
                break

            if raw.startswith("/总结"):
                msgs = store.get_recent_messages(session_id, limit=80)
                print(f"\n[{settings.bot_name}] 正在翻看最近 {len(msgs)} 条记录...")
                summary = await llm.summarize_chat(messages=msgs, scope_label=f"最近 {len(msgs)} 条消息")
                print(f"\n[{settings.bot_name}]:\n{summary}")
                continue

            if raw.startswith("/记住"):
                parts = raw.split(maxsplit=2)
                if len(parts) < 3:
                    print("用法：/记住 昵称 备注内容")
                    continue
                nick, memo = parts[1], parts[2]
                fake_uid = f"qq:user:{abs(hash(nick)) % 1_000_000 + 10000}"
                store.upsert_user_profile(session_id, fake_uid, nick, memo)
                print(f"[{settings.bot_name}]: 记在小本本上啦喵~ 「{nick}」：{memo}")
                continue

            images: list[PreparedImage] = []
            silent_only = False
            sender = "测试群友"
            content = raw

            if raw.startswith("/img "):
                rest = raw[5:].strip()
                if rest.startswith('"') and '"' in rest[1:]:
                    end_idx = rest.index('"', 1)
                    img_path_str = rest[1:end_idx]
                    content = rest[end_idx + 1 :].strip() or "[发了一张图片/表情包]"
                else:
                    parts = rest.split(maxsplit=1)
                    img_path_str = parts[0]
                    content = parts[1].strip() if len(parts) > 1 else "[发了一张图片/表情包]"

                img_path = Path(img_path_str).expanduser()
                if not img_path.is_file():
                    print(f"找不到图片文件：{img_path}")
                    continue
                processed = await asyncio.to_thread(_process_image_sync, img_path.read_bytes())
                images.append(PreparedImage(data=processed, mime_type="image/jpeg", source_url=str(img_path)))
            else:
                if content.startswith("~"):
                    silent_only = True
                    content = content[1:].strip()
                if ":" in content or "：" in content:
                    sep = "：" if "：" in content else ":"
                    maybe_nick, maybe_text = content.split(sep, 1)
                    if 1 <= len(maybe_nick.strip()) <= 12 and maybe_text.strip():
                        sender = maybe_nick.strip()
                        content = maybe_text.strip()

            fake_uid = f"qq:user:{abs(hash(sender)) % 1_000_000 + 10000}"
            row_id = store.save_message(
                session_id=session_id,
                user_id=fake_uid,
                nickname=sender,
                role="user",
                content=content,
            )

            if silent_only:
                print(f"  (已记录群聊背景消息 -> {sender}: {content})")
                continue

            recent = store.get_recent_messages(session_id, limit=settings.context_limit + 1)
            recent_without_current = [m for m in recent if m.id != row_id][-settings.context_limit :]
            profiles = store.get_session_profiles(session_id)

            result = await llm.chat_reply_with_tools(
                recent_messages=recent_without_current,
                current_sender=sender,
                current_content=content,
                images=images,
                profiles=profiles,
                is_direct=True,
            )
            reply = result.text
            store.save_message(
                session_id=session_id,
                user_id="qq:user:99999",
                nickname=settings.bot_name,
                role="assistant",
                content=reply,
            )
            print(f"\n[{settings.bot_name}]: {reply}")
    finally:
        store.close()


# === 3. 本地假 NapCat OneBot v11 WebSocket 服务器（端到端测试 main.py） ===
async def run_mock_napcat(group_id: int) -> None:
    import websockets

    host, port = "127.0.0.1", 3001
    self_id = 999999999
    connected_clients: set[Any] = set()
    msg_cache: dict[int, dict[str, Any]] = {}
    msg_seq = 1000

    async def handler(ws: Any) -> None:
        connected_clients.add(ws)
        print(f"\n[MockNapCat] 机器人已连接！当前测试群号={group_id}（请确保 .env 的 ALLOWED_GROUPS 包含 {group_id}）")
        await ws.send(
            json.dumps(
                {
                    "time": int(time.time()),
                    "self_id": self_id,
                    "post_type": "meta_event",
                    "meta_event_type": "lifecycle",
                    "sub_type": "connect",
                }
            )
        )
        try:
            async for raw in ws:
                data = json.loads(raw)
                action = data.get("action")
                params = data.get("params") or {}
                echo = data.get("echo")

                if action == "send_group_msg":
                    nonlocal msg_seq
                    msg_seq += 1
                    segs = params.get("message") or []
                    text = "".join(
                        str(s.get("data", {}).get("text", ""))
                        for s in segs
                        if isinstance(s, dict) and s.get("type") == "text"
                    )
                    print(f"\n[机器人回复 -> 群 {params.get('group_id')}]:\n{text}\n")
                    await ws.send(
                        json.dumps(
                            {
                                "status": "ok",
                                "retcode": 0,
                                "data": {"message_id": msg_seq},
                                "echo": echo,
                            }
                        )
                    )
                elif action == "get_msg":
                    target_id = int(params.get("message_id", 0))
                    cached = msg_cache.get(target_id)
                    await ws.send(
                        json.dumps(
                            {
                                "status": "ok" if cached else "failed",
                                "retcode": 0 if cached else 100,
                                "data": cached or {},
                                "echo": echo,
                            }
                        )
                    )
        finally:
            connected_clients.discard(ws)
            print("\n[MockNapCat] 机器人已断开连接。")

    async with websockets.serve(handler, host, port):
        print("=" * 60)
        print(f"Mock NapCat OneBot v11 服务器已启动: ws://{host}:{port}")
        print("请在另一个终端运行: python src/main.py")
        print(f"注意: .env 中请将 ALLOWED_GROUPS 设为包含 {group_id}")
        print("输入格式：直接输入文本将自动 @机器人 发送；输入 /exit 退出。")
        print("=" * 60)

        while True:
            text = (await asyncio.to_thread(input, "\n[发送模拟群消息] > ")).strip()
            if not text:
                continue
            if text in {"/exit", "/quit"}:
                break
            if not connected_clients:
                print("尚未检测到 main.py 连接，请先在另一个终端运行 python src/main.py")
                continue

            msg_seq += 1
            segments: list[dict[str, Any]] = []
            if not text.startswith("/"):
                segments.append({"type": "at", "data": {"qq": str(self_id)}})
            segments.append({"type": "text", "data": {"text": f" {text}" if segments else text}})

            event = {
                "time": int(time.time()),
                "self_id": self_id,
                "post_type": "message",
                "message_type": "group",
                "sub_type": "normal",
                "message_id": msg_seq,
                "group_id": group_id,
                "user_id": 123456,
                "sender": {"user_id": 123456, "nickname": "测试群友", "card": "测试群友"},
                "message": segments,
                "raw_message": text,
            }
            msg_cache[msg_seq] = event
            payload = json.dumps(event, ensure_ascii=False)
            await asyncio.gather(*(c.send(payload) for c in list(connected_clients)))


def main() -> None:
    mode = sys.argv[1].lower() if len(sys.argv) > 1 else "unit"
    if mode == "unit":
        pattern = sys.argv[2] if len(sys.argv) > 2 else "test_*.py"
        if not run_unit_tests(pattern=pattern):
            sys.exit(1)
    elif mode == "chat":
        asyncio.run(run_interactive_chat())
    elif mode == "mock-napcat":
        gid = int(sys.argv[2]) if len(sys.argv) > 2 and sys.argv[2].isdigit() else 100001
        asyncio.run(run_mock_napcat(gid))
    else:
        print("未知模式，请使用: unit [pattern] | chat | mock-napcat")
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
