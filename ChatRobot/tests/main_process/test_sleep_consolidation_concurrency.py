"""v0.7.0 P1-5 休眠巩固并发、中断与墓碑回归测试。

测试使用真实临时 SQLite、MemoryStore 和 LivingMemoryRepository。暂停点发生在
仓储事务提交之后，避免测试把等待事件放进数据库锁临界区。
"""

from __future__ import annotations

import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path

import tests  # noqa: F401
from core.memory import MemoryStore, compute_content_hash
from core.memory.living_memory_store import MAX_NEEDS_APPROVAL_CANDIDATES
from core.persona.state import PresetKnobs, StateEngine
from core.simulation import run_sleep_consolidation_batch

DAY_SEC = 86400


class TestSleepConsolidationConcurrency(unittest.TestCase):
    """验证巩固小事务不会阻塞主链路，且中断后可幂等续跑。"""

    def _seed_expired_candidates(self, store: MemoryStore, *, run_ts: int, count: int) -> None:
        for index in range(count):
            candidate_id = store.living.upsert_memory_candidate(
                "qq:dm:10001",
                f"过期候选-{index}",
                subject_user_id="qq:user:10001",
                confidence=0.9,
                expires_at=run_ts - 1,
                now_ts=run_ts - 100,
            )
            self.assertIsNotNone(candidate_id)

    def _seed_deep_memories(self, store: MemoryStore, *, base_ts: int, count: int) -> None:
        for index in range(count):
            content = f"深层记忆-{index}"
            candidate_id = store.living.upsert_memory_candidate(
                "qq:dm:10001",
                content,
                subject_user_id="qq:user:10001",
                confidence=0.9,
                now_ts=base_ts + index,
            )
            self.assertIsNotNone(candidate_id)
            self.assertEqual(
                store.living.upsert_memory_candidate(
                    "qq:dm:10001",
                    content,
                    subject_user_id="qq:user:10001",
                    confidence=0.9,
                    now_ts=base_ts + index + DAY_SEC,
                ),
                candidate_id,
            )
        report = run_sleep_consolidation_batch(
            store.living,
            now_ts=base_ts + 2 * DAY_SEC,
            batch_size=count,
        )
        self.assertEqual(report.promoted_ids, ())
        self.assertEqual(len(report.approval_required_ids), count)
        for candidate_id in report.approval_required_ids:
            self.assertIsNotNone(
                store.living.promote_candidate_to_deep_memory(
                    candidate_id,
                    now_ts=base_ts + 2 * DAY_SEC,
                )
            )

    @staticmethod
    def _snapshot(path: Path) -> tuple[tuple[object, ...], ...]:
        connection = sqlite3.connect(path)
        try:
            rows: list[tuple[object, ...]] = []
            for table, columns in (
                (
                    "memory_candidates",
                    ("id", "status", "evidence_count", "updated_at"),
                ),
                (
                    "deep_memories",
                    ("id", "source_candidate_id", "status", "retention_weight", "updated_at"),
                ),
                ("prospective_notes", ("id", "status", "updated_at")),
            ):
                quoted = ", ".join(columns)
                rows.extend(
                    (table, *row)
                    for row in connection.execute(f"SELECT {quoted} FROM {table} ORDER BY id")
                )
            return tuple(rows)
        finally:
            connection.close()

    def _prepare_store(self, root: Path, *, count: int = 20) -> tuple[MemoryStore, int]:
        store = MemoryStore(root / "memory.db")
        base_ts = 1_775_000_000
        self._seed_deep_memories(store, base_ts=base_ts, count=count)
        run_ts = base_ts + 9 * DAY_SEC
        self._seed_expired_candidates(store, run_ts=run_ts, count=count)
        return store, run_ts

    def test_main_chain_writes_while_batch_waits_after_commit(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store, run_ts = self._prepare_store(Path(temp_dir), count=20)
            entered = threading.Event()
            release = threading.Event()
            original = store.living.update_candidate_status
            paused = False

            def paused_update(candidate_id: int, status: str, *, now_ts: int | None = None) -> bool:
                nonlocal paused
                result = original(candidate_id, status, now_ts=now_ts)
                if not paused:
                    paused = True
                    entered.set()
                    self.assertTrue(release.wait(5.0), "巩固暂停点未在测试超时内释放")
                return result

            store.living.update_candidate_status = paused_update
            errors: list[BaseException] = []

            def consolidate() -> None:
                try:
                    report = run_sleep_consolidation_batch(
                        store.living,
                        now_ts=run_ts,
                        batch_size=20,
                    )
                    self.assertEqual(report.candidates_expired, 20)
                    self.assertEqual(report.memories_decayed, 20)
                except BaseException as exc:  # pragma: no cover - 仅转发线程异常
                    errors.append(exc)

            worker = threading.Thread(target=consolidate)
            worker.start()
            self.assertTrue(entered.wait(5.0), "巩固没有到达事务提交后的暂停点")

            started = time.monotonic()
            store.save_message(
                session_id="qq:dm:10001",
                user_id="qq:user:10001",
                nickname="synthetic",
                role="user",
                content="主链路并发写入",
                message_id="concurrency-1",
                created_at=run_ts,
            )
            engine = StateEngine(store.db, knobs=PresetKnobs())
            engine.advance_time(run_ts, local_hour=3, update_last_active=False)
            store.living.record_relation_interaction(
                "qq:dm:10001",
                "qq:user:10001",
                affinity_delta=0.1,
                now_ts=run_ts,
            )
            elapsed = time.monotonic() - started
            self.assertLess(elapsed, 2.0, "主链路写入被整批巩固阻塞")
            release.set()
            worker.join(10.0)
            self.assertFalse(worker.is_alive(), "巩固线程没有在释放后结束")
            self.assertEqual(errors, [])
            store.close()

    def test_interrupted_batches_resume_to_same_state(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            baseline, run_ts = self._prepare_store(root / "baseline", count=20)
            run_sleep_consolidation_batch(baseline.living, now_ts=run_ts, batch_size=20)
            run_sleep_consolidation_batch(baseline.living, now_ts=run_ts + 1, batch_size=20)
            baseline.close()
            expected = self._snapshot(root / "baseline" / "memory.db")

            for interrupt_at in (1, 10, 20):
                store, current_ts = self._prepare_store(
                    root / f"interrupt-{interrupt_at}", count=20
                )
                original = store.living.update_candidate_status
                calls = 0

                def interrupted_update(
                    candidate_id: int,
                    status: str,
                    *,
                    now_ts: int | None = None,
                    _original=original,
                    _interrupt_at=interrupt_at,
                ) -> bool:
                    nonlocal calls
                    result = _original(candidate_id, status, now_ts=now_ts)
                    calls += 1
                    if calls == _interrupt_at:
                        raise RuntimeError("synthetic consolidation interruption")
                    return result

                store.living.update_candidate_status = interrupted_update
                with self.assertRaises(RuntimeError):
                    run_sleep_consolidation_batch(store.living, now_ts=current_ts, batch_size=20)
                store.living.update_candidate_status = original
                run_sleep_consolidation_batch(store.living, now_ts=current_ts, batch_size=20)
                run_sleep_consolidation_batch(store.living, now_ts=current_ts + 1, batch_size=20)
                store.close()
                self.assertEqual(
                    self._snapshot(root / f"interrupt-{interrupt_at}" / "memory.db"), expected
                )

    def test_tombstoned_candidate_cannot_reappear_after_interruption(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = MemoryStore(Path(temp_dir) / "memory.db")
            run_ts = 1_775_000_000
            candidate_id = store.living.upsert_memory_candidate(
                "qq:dm:10001",
                "被撤回的候选",
                subject_user_id="qq:user:10001",
                confidence=0.9,
                now_ts=run_ts,
            )
            self.assertIsNotNone(candidate_id)
            self.assertTrue(
                store.living.add_tombstone(
                    "memory_candidates",
                    str(candidate_id),
                    content_hash=compute_content_hash("被撤回的候选"),
                    now_ts=run_ts + 1,
                )
            )
            report = run_sleep_consolidation_batch(
                store.living,
                now_ts=run_ts + 2,
                batch_size=20,
            )
            self.assertEqual(report.promoted_ids, ())
            self.assertEqual(store.living.list_pending_candidates(limit=20), [])
            with store.db.lock:
                status = store.db.conn.execute(
                    "SELECT status FROM memory_candidates WHERE id = ?", (candidate_id,)
                ).fetchone()[0]
            self.assertEqual(status, "rejected")
            store.close()

    def test_concurrent_race_for_last_needs_approval_slot_allows_at_most_one_winner(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "race_cap.db"
            t0 = 1_775_100_000
            seed_store = MemoryStore(db_path)
            for idx in range(MAX_NEEDS_APPROVAL_CANDIDATES - 1):
                cid = seed_store.living.upsert_memory_candidate(
                    "qq:dm:10001",
                    f"已占槽待审候选-{idx}",
                    subject_user_id="qq:user:10001",
                    confidence=0.9,
                    now_ts=t0 + idx,
                )
                assert cid is not None
                self.assertEqual(
                    seed_store.living.mark_candidate_needs_approval(cid, now_ts=t0 + 100),
                    "moved",
                )

            racer_ids: list[int] = []
            for label in ("A", "B"):
                cid = seed_store.living.upsert_memory_candidate(
                    "qq:group:100001",
                    f"争抢第20个名额候选-{label}",
                    subject_user_id="qq:user:20001",
                    confidence=0.9,
                    now_ts=t0,
                )
                assert cid is not None
                seed_store.living.upsert_memory_candidate(
                    "qq:group:100001",
                    f"争抢第20个名额候选-{label}",
                    subject_user_id="qq:user:20001",
                    confidence=0.9,
                    now_ts=t0 + DAY_SEC,
                )
                racer_ids.append(cid)
            seed_store.close()

            # 使用两个独立 SQLite 连接并发争抢第 20 个名额，验证 BEGIN IMMEDIATE 数据库级原子性
            barrier = threading.Barrier(2)
            outcomes: dict[int, str] = {}
            errors: list[BaseException] = []
            race_ts = t0 + 2 * DAY_SEC

            def worker(candidate_id: int) -> None:
                conn_store = MemoryStore(db_path)
                try:
                    barrier.wait(5.0)
                    outcomes[candidate_id] = conn_store.living.mark_candidate_needs_approval(
                        candidate_id,
                        now_ts=race_ts,
                    )
                except BaseException as exc:  # pragma: no cover - 仅转发线程异常
                    errors.append(exc)
                finally:
                    conn_store.close()

            threads = [threading.Thread(target=worker, args=(cid,)) for cid in racer_ids]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10.0)
                self.assertFalse(thread.is_alive())

            self.assertEqual(errors, [])
            self.assertEqual(sorted(outcomes.values()), ["cap_reached", "moved"])

            verify_store = MemoryStore(db_path)
            try:
                active = verify_store.living.list_needs_approval_candidates(
                    limit=30,
                    now_ts=race_ts,
                )
                self.assertEqual(len(active), MAX_NEEDS_APPROVAL_CANDIDATES)
                loser_id = next(cid for cid, res in outcomes.items() if res == "cap_reached")
                loser = verify_store.living.get_candidate(loser_id)
                assert loser is not None
                self.assertEqual(loser.status, "pending")
                self.assertEqual(loser.evidence_count, 2)
                self.assertEqual(loser.first_seen_at, t0)
                self.assertEqual(loser.last_seen_at, t0 + DAY_SEC)
            finally:
                verify_store.close()

    def test_interrupted_needs_approval_batch_resumes_idempotently(self) -> None:
        def _seed_pending_eligible(store: MemoryStore, *, base_ts: int, count: int) -> None:
            for idx in range(count):
                text = f"待审中断续跑候选-{idx}"
                cid = store.living.upsert_memory_candidate(
                    "qq:dm:10001",
                    text,
                    subject_user_id="qq:user:10001",
                    confidence=0.9,
                    now_ts=base_ts + idx,
                )
                assert cid is not None
                store.living.upsert_memory_candidate(
                    "qq:dm:10001",
                    text,
                    subject_user_id="qq:user:10001",
                    confidence=0.9,
                    now_ts=base_ts + idx + DAY_SEC,
                )

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            base_ts = 1_775_200_000
            run_ts = base_ts + 2 * DAY_SEC

            baseline = MemoryStore(root / "baseline.db")
            _seed_pending_eligible(baseline, base_ts=base_ts, count=10)
            r_base = run_sleep_consolidation_batch(baseline.living, now_ts=run_ts, batch_size=10)
            self.assertEqual(r_base.promoted_ids, ())
            self.assertEqual(len(r_base.approval_required_ids), 10)
            baseline.close()
            expected = self._snapshot(root / "baseline.db")

            resumed = MemoryStore(root / "resumed.db")
            _seed_pending_eligible(resumed, base_ts=base_ts, count=10)
            original_mark = resumed.living.mark_candidate_needs_approval
            calls = 0

            def interrupted_mark(
                candidate_id: int,
                *,
                max_pending_approvals: int = MAX_NEEDS_APPROVAL_CANDIDATES,
                approval_ttl_seconds: int = 7 * DAY_SEC,
                now_ts: int | None = None,
            ) -> str:
                nonlocal calls
                result = original_mark(
                    candidate_id,
                    max_pending_approvals=max_pending_approvals,
                    approval_ttl_seconds=approval_ttl_seconds,
                    now_ts=now_ts,
                )
                calls += 1
                if calls == 4:
                    raise RuntimeError("synthetic approval transition interruption")
                return result

            resumed.living.mark_candidate_needs_approval = interrupted_mark
            with self.assertRaises(RuntimeError):
                run_sleep_consolidation_batch(resumed.living, now_ts=run_ts, batch_size=10)
            resumed.living.mark_candidate_needs_approval = original_mark
            r_resume = run_sleep_consolidation_batch(resumed.living, now_ts=run_ts, batch_size=10)
            self.assertEqual(r_resume.promoted_ids, ())
            self.assertEqual(len(r_resume.approval_required_ids), 6)
            r_again = run_sleep_consolidation_batch(resumed.living, now_ts=run_ts, batch_size=10)
            self.assertEqual(r_again.promoted_ids, ())
            self.assertEqual(r_again.approval_required_ids, ())
            resumed.close()
            self.assertEqual(self._snapshot(root / "resumed.db"), expected)


if __name__ == "__main__":
    unittest.main()
