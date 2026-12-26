"""连发消息合并器 (MessageDebouncer，基于命名空间会话 ID) 异步单元测试。"""

from __future__ import annotations

import asyncio
import unittest

import tests  # noqa: F401
from core.pacing import MessageDebouncer


class TestMessageDebouncer(unittest.IsolatedAsyncioTestCase):
    async def test_burst_merge_max_items_clear_and_override(self) -> None:
        flushed: list[tuple[str, list[str]]] = []

        async def _on_flush(sid: str, batch: list[str]) -> None:
            flushed.append((sid, list(batch)))

        debouncer: MessageDebouncer[str] = MessageDebouncer(
            on_flush=_on_flush,
            get_delay=lambda: 0.12,
            max_items=4,
        )
        slow_debouncer: MessageDebouncer[str] = MessageDebouncer(
            on_flush=_on_flush,
            get_delay=lambda: 10.0,
            max_items=4,
        )
        try:
            # 1) 连续发 3 条合并为 1 批
            s1 = "qq:group:1001"
            debouncer.push(s1, "暮暮")
            await asyncio.sleep(0.03)
            debouncer.push(s1, "问你个事")
            await asyncio.sleep(0.03)
            debouncer.push(s1, "晚上吃啥")
            self.assertTrue(debouncer.has_pending(s1))
            self.assertEqual(debouncer.peek_items(s1), ["暮暮", "问你个事", "晚上吃啥"])
            await asyncio.sleep(0.22)
            self.assertEqual(flushed, [(s1, ["暮暮", "问你个事", "晚上吃啥"])])

            # 2) 达到 max_items=4 时立即刷出
            s2 = "bilibili:group:1002"
            for i in range(4):
                debouncer.push(s2, f"第{i + 1}条")
            await asyncio.sleep(0.05)
            self.assertEqual(flushed[-1], (s2, ["第1条", "第2条", "第3条", "第4条"]))

            # 3) clear_session 取消待发缓冲
            s3 = "qq:dm:1003"
            debouncer.push(s3, "清空前的旧消息")
            self.assertTrue(debouncer.has_pending(s3))
            debouncer.clear_session(s3)
            self.assertFalse(debouncer.has_pending(s3))
            await asyncio.sleep(0.16)
            self.assertTrue(all(sid != s3 for sid, _ in flushed))

            # 4) delay_override 热聊追问极速刷出
            s4 = "qq:group:1004"
            slow_debouncer.push(s4, "追问一下", delay_override=0.05)
            await asyncio.sleep(0.14)
            self.assertEqual(flushed[-1], (s4, ["追问一下"]))
        finally:
            await slow_debouncer.cancel_all()
            await debouncer.cancel_all()


if __name__ == "__main__":
    unittest.main()
