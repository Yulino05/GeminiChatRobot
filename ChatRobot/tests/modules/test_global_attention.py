"""纯内存全局 AttentionState、纯 Reducer 与 GlobalAttentionTracker 单元测试。"""

from __future__ import annotations

import ast
import asyncio
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, fields
from pathlib import Path

from core.simulation import (
    DEFAULT_ATTENTION_HALF_LIFE_SECONDS,
    AttentionModulation,
    AttentionState,
    GlobalAttentionTracker,
    reduce_attention_state,
)
from core.simulation import attention as attention_module


class _FakeClock:
    def __init__(self, initial: float = 100.0) -> None:
        self.now = float(initial)
        self._lock = threading.Lock()

    def __call__(self) -> float:
        with self._lock:
            return self.now

    def advance(self, delta: float) -> float:
        with self._lock:
            self.now += float(delta)
            return self.now


class TestGlobalAttention(unittest.TestCase):
    def test_exponential_decay_clamping_and_clock_safety(self) -> None:
        self.assertEqual(DEFAULT_ATTENTION_HALF_LIFE_SECONDS, 90.0)

        s0 = AttentionState()
        s1 = reduce_attention_state(
            s0,
            scope_id="qq:group:1001",
            weight=0.80,
            hold_seconds=60.0,
            now_mono=100.0,
        )
        self.assertEqual(s1.focused_scope_id, "qq:group:1001")
        self.assertAlmostEqual(s1.attention_load, 0.80, places=6)
        self.assertAlmostEqual(s1.focus_until_mono, 160.0, places=6)
        self.assertAlmostEqual(s1.updated_at_mono, 100.0, places=6)

        # 经过 1 个半衰期（90s），负载衰减为一半，焦点已过 160.0 自动清空
        s2 = reduce_attention_state(
            s1,
            scope_id=None,
            weight=0.0,
            hold_seconds=0.0,
            now_mono=190.0,
        )
        self.assertIsNone(s2.focused_scope_id)
        self.assertAlmostEqual(s2.attention_load, 0.40, places=6)

        # 再过 1 个半衰期（90s），负载继续减半至 0.20
        s3 = reduce_attention_state(
            s2,
            scope_id=None,
            weight=0.0,
            hold_seconds=0.0,
            now_mono=280.0,
        )
        self.assertAlmostEqual(s3.attention_load, 0.20, places=6)

        # 连续高脉冲钳制上限 1.0，负/零 dt 安全不放大
        s4 = reduce_attention_state(
            s3,
            scope_id="qq:group:1001",
            weight=5.0,
            hold_seconds=30.0,
            now_mono=280.0,
        )
        self.assertAlmostEqual(s4.attention_load, 1.0, places=6)

        s5 = reduce_attention_state(
            s4,
            scope_id=None,
            weight=0.0,
            hold_seconds=0.0,
            now_mono=270.0,
        )
        self.assertAlmostEqual(s5.attention_load, 1.0, places=6)
        self.assertAlmostEqual(s5.updated_at_mono, 280.0, places=6)

        with self.assertRaises(ValueError):
            reduce_attention_state(
                s0,
                scope_id="qq:group:1001",
                weight=0.3,
                hold_seconds=10.0,
                now_mono=10.0,
                half_life_seconds=0.0,
            )
        with self.assertRaises(ValueError):
            GlobalAttentionTracker(half_life_seconds=-5.0)

    def test_focus_expiration_and_hold_extension(self) -> None:
        clock = _FakeClock(initial=50.0)
        tracker = GlobalAttentionTracker(clock=clock, half_life_seconds=90.0)

        snap = tracker.record_activity("qq:dm:10001", weight=0.35, hold_seconds=60.0)
        self.assertEqual(snap.focused_scope_id, "qq:dm:10001")
        self.assertAlmostEqual(snap.focus_until_mono, 110.0, places=6)

        # 59.9s 时焦点仍有效
        clock.advance(59.9)
        snap_before = tracker.get_snapshot()
        self.assertEqual(snap_before.focused_scope_id, "qq:dm:10001")

        # 到达 60.0s（now_mono == focus_until_mono == 110.0）时清空焦点
        clock.advance(0.1)
        snap_expired = tracker.get_snapshot()
        self.assertIsNone(snap_expired.focused_scope_id)
        self.assertGreater(snap_expired.attention_load, 0.0)

        # 较长已有持有期不会被较短新脉冲缩短
        tracker.record_activity("qq:group:1001", weight=0.30, hold_seconds=120.0)
        clock.advance(10.0)
        snap_short = tracker.record_activity(
            "bilibili:feed:auto_browse", weight=0.25, hold_seconds=45.0
        )
        self.assertEqual(snap_short.focused_scope_id, "bilibili:feed:auto_browse")
        self.assertAlmostEqual(snap_short.focus_until_mono, 230.0, places=6)

    def test_same_scope_no_suppression_vs_cross_scope_modulation(self) -> None:
        clock = _FakeClock(initial=200.0)
        tracker = GlobalAttentionTracker(clock=clock, half_life_seconds=90.0)

        # 初始空闲：无抑制
        idle_mod = tracker.compute_modulation("qq:group:2002")
        self.assertEqual(idle_mod.prob_multiplier, 1.0)
        self.assertEqual(idle_mod.delay_multiplier, 1.0)
        self.assertEqual(idle_mod.attention_load, 0.0)
        self.assertFalse(idle_mod.is_focused_elsewhere)

        # A 群活跃（load = 0.60, hold = 60s）
        tracker.record_activity("qq:group:1001", weight=0.60, hold_seconds=60.0)

        # 同群（A 群）评估：绝不自我抑制
        same_mod = tracker.compute_modulation("qq:group:1001")
        self.assertFalse(same_mod.is_focused_elsewhere)
        self.assertAlmostEqual(same_mod.prob_multiplier, 1.0, places=6)
        self.assertAlmostEqual(same_mod.delay_multiplier, 1.0, places=6)
        self.assertAlmostEqual(same_mod.attention_load, 0.60, places=6)

        # 异群（B 群）评估：平滑压低触发概率并拉长防抖延迟
        other_mod = tracker.compute_modulation("qq:group:2002")
        self.assertTrue(other_mod.is_focused_elsewhere)
        self.assertAlmostEqual(other_mod.prob_multiplier, 1.0 - 0.55 * 0.60, places=6)
        self.assertAlmostEqual(other_mod.delay_multiplier, 1.0 + 0.80 * 0.60, places=6)
        self.assertAlmostEqual(other_mod.attention_load, 0.60, places=6)

        # 满载边界（load = 1.0）：prob = 0.45 >= 0.35，delay = 1.8 <= 1.8
        tracker.record_activity("qq:group:1001", weight=1.0, hold_seconds=60.0)
        sat_mod = tracker.compute_modulation("qq:group:2002")
        self.assertTrue(sat_mod.is_focused_elsewhere)
        self.assertAlmostEqual(sat_mod.prob_multiplier, 0.45, places=6)
        self.assertAlmostEqual(sat_mod.delay_multiplier, 1.80, places=6)

        # 超过 hold_seconds 后，即使仍有残余衰减负载，也不再按焦点抑制异群
        clock.advance(61.0)
        expired_mod = tracker.compute_modulation("qq:group:2002")
        self.assertFalse(expired_mod.is_focused_elsewhere)
        self.assertEqual(expired_mod.prob_multiplier, 1.0)
        self.assertEqual(expired_mod.delay_multiplier, 1.0)
        self.assertGreater(expired_mod.attention_load, 0.0)

        tracker.reset()
        reset_snap = tracker.get_snapshot()
        self.assertIsNone(reset_snap.focused_scope_id)
        self.assertEqual(reset_snap.attention_load, 0.0)

    def test_privacy_boundary_and_no_session_leakage(self) -> None:
        clock = _FakeClock(initial=10.0)
        tracker = GlobalAttentionTracker(clock=clock)
        secret_scope = "qq:group:987654321"
        tracker.record_activity(secret_scope, weight=0.50, hold_seconds=60.0)

        mod = tracker.compute_modulation("qq:group:123456")
        field_names = {f.name for f in fields(AttentionModulation)}
        self.assertEqual(
            field_names,
            {"prob_multiplier", "delay_multiplier", "attention_load", "is_focused_elsewhere"},
        )
        self.assertNotIn(secret_scope, repr(mod))
        self.assertNotIn("987654321", str(asdict(mod)))

        # 静态语法树校验：attention.py 无 await、无 sqlite3、无跨层违禁导入
        src_path = Path(attention_module.__file__).resolve()
        tree = ast.parse(src_path.read_text(encoding="utf-8"), filename=str(src_path))
        await_nodes = [
            n for n in ast.walk(tree) if isinstance(n, (ast.Await, ast.AsyncFunctionDef))
        ]
        self.assertEqual(await_nodes, [])

        imported_modules: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported_modules.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported_modules.add(node.module)
        for mod_name in imported_modules:
            self.assertFalse(mod_name.startswith(("adapters", "integrations", "sqlite3")))
            self.assertNotEqual(mod_name, "core.brain")

    def test_multithreaded_and_asyncio_concurrent_stress(self) -> None:
        clock = _FakeClock(initial=1000.0)
        tracker = GlobalAttentionTracker(clock=clock, half_life_seconds=90.0)
        scopes = [
            "qq:group:1001",
            "qq:group:1002",
            "qq:group:1003",
            "qq:dm:10001",
            "bilibili:feed:auto_browse",
        ]
        errors: list[BaseException] = []
        err_lock = threading.Lock()

        def _thread_worker(worker_idx: int) -> None:
            try:
                for step in range(80):
                    clock.advance(0.25)
                    scope = scopes[(worker_idx + step) % len(scopes)]
                    if step % 25 == 24 and worker_idx == 0:
                        tracker.reset()
                    elif step % 2 == 0:
                        st = tracker.record_activity(scope, weight=0.22, hold_seconds=30.0)
                        self.assertGreaterEqual(st.attention_load, 0.0)
                        self.assertLessEqual(st.attention_load, 1.0)
                    else:
                        mod = tracker.compute_modulation(scope)
                        self.assertGreaterEqual(mod.prob_multiplier, 0.35)
                        self.assertLessEqual(mod.prob_multiplier, 1.0)
                        self.assertGreaterEqual(mod.delay_multiplier, 1.0)
                        self.assertLessEqual(mod.delay_multiplier, 1.8)
                        self.assertGreaterEqual(mod.attention_load, 0.0)
                        self.assertLessEqual(mod.attention_load, 1.0)
            except BaseException as exc:  # pragma: no cover - collected for assertion
                with err_lock:
                    errors.append(exc)

        async def _async_stress() -> None:
            async def _coro_worker(task_idx: int) -> None:
                for step in range(40):
                    scope = scopes[(task_idx + step) % len(scopes)]
                    tracker.record_activity(scope, weight=0.15, hold_seconds=45.0)
                    await asyncio.sleep(0)
                    mod = tracker.compute_modulation(scopes[(task_idx + step + 1) % len(scopes)])
                    self.assertGreaterEqual(mod.prob_multiplier, 0.35)
                    self.assertLessEqual(mod.prob_multiplier, 1.0)
                    self.assertGreaterEqual(mod.delay_multiplier, 1.0)
                    self.assertLessEqual(mod.delay_multiplier, 1.8)
                    snap = tracker.get_snapshot()
                    self.assertGreaterEqual(snap.attention_load, 0.0)
                    self.assertLessEqual(snap.attention_load, 1.0)

            with ThreadPoolExecutor(max_workers=8) as pool:
                futures = [pool.submit(_thread_worker, idx) for idx in range(8)]
                await asyncio.gather(*(_coro_worker(idx) for idx in range(16)))
                for fut in futures:
                    fut.result()

        asyncio.run(_async_stress())
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
