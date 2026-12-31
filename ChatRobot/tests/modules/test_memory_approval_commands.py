"""主人私聊活体记忆审批指令、前置零 SQL 拦截、幂等语义与脱敏审计离线测试。"""

from __future__ import annotations

import time
import unittest
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any
from unittest.mock import patch

import tests  # noqa: F401
from actions import ActionRegistry
from core.changelog_tool import ChangelogManager
from core.commands import CommandContext, CommandHandler
from core.config import Settings
from core.content_assets import (
    CatchphraseManager,
    FoodLexiconManager,
    MemeManager,
    StickerManager,
)
from core.memory import MemoryStore
from core.memory.living_memory_store import (
    NEEDS_APPROVAL_TTL_SECONDS,
    CandidateConflictStatus,
    CandidateSourceKind,
    compute_content_hash,
    make_candidate_meta,
)
from core.pacing import DynamicInterjectionTracker, MessageDebouncer
from skills import SkillRegistry
from tests.support import make_test_env

OWNER_UID = "qq:user:10001"
ADMIN_UID = "qq:user:30001"
USER_UID = "qq:user:20001"
OWNER_DM_SESSION = "qq:dm:10001"
GROUP_SESSION = "qq:group:665544"
SENSITIVE_DM_SESSION = "qq:dm:778899"
PUBLIC_THREAD_SESSION = "bilibili:thread:pub_thread_01"

SENTINEL_CONTENT = "绝密哨兵偏好内容_不可泄露给日志或群聊"
SENTINEL_NICKNAME = "哨兵昵称_绝密"


@dataclass
class _ApprovalHarness:
    handler: CommandHandler
    store: MemoryStore
    replies: list[str]
    sql_log: list[str]

    def clear(self) -> None:
        self.replies.clear()
        self.sql_log.clear()

    def ctx(
        self,
        text: str,
        *,
        uid: str = OWNER_UID,
        is_private: bool = True,
        is_public: bool = False,
        session_id: str | None = None,
        nickname: str = SENTINEL_NICKNAME,
    ) -> CommandContext:
        resolved_sid = session_id or (
            PUBLIC_THREAD_SESSION
            if is_public
            else (OWNER_DM_SESSION if is_private else GROUP_SESSION)
        )
        target_id = "10001" if is_private else "665544"
        return CommandContext(
            session_id=resolved_sid,
            target_id=target_id,
            user_id=uid,
            self_id="qq:user:99999",
            message_id=100,
            nickname=nickname,
            text=text,
            at_user_ids=[],
            is_private=is_private,
            is_at_bot=True,
            is_public_channel=is_public,
        )

    def seed_needs_approval(
        self,
        *,
        session_id: str = SENSITIVE_DM_SESSION,
        content: str = SENTINEL_CONTENT,
        category: str = "preference",
        confidence: float = 0.82,
        now_ts: int,
        expires_at: int | None = None,
        source_kind: CandidateSourceKind = CandidateSourceKind.USER_EXPLICIT,
        conflict_status: CandidateConflictStatus = CandidateConflictStatus.NONE,
        conflict_target_ids: tuple[int, ...] = (),
    ) -> int:
        cand_id = self.store.living.upsert_memory_candidate(
            session_id,
            content,
            subject_user_id=OWNER_UID,
            category=category,
            confidence=confidence,
            expires_at=expires_at,
            now_ts=now_ts,
        )
        assert cand_id is not None
        outcome = self.store.living.mark_candidate_needs_approval(cand_id, now_ts=now_ts)
        assert outcome == "moved"
        self.store.living.save_candidate_meta(
            cand_id,
            make_candidate_meta(
                source_kind,
                conflict_status=conflict_status,
                conflict_target_ids=conflict_target_ids,
            ),
            now_ts=now_ts,
        )
        return cand_id


@contextmanager
def _build_harness() -> Iterator[_ApprovalHarness]:
    with make_test_env() as env:
        env_path = env.root / ".env"
        env_path.write_text(
            "BOT_NAME=暮暮\n"
            "COMMAND_PREFIX=暮暮\n"
            "OWNER_QQ=10001\n"
            "ADMIN_USERS=30001\n"
            "ALLOWED_GROUPS=665544\n"
            "ALLOWED_PRIVATE_USERS=10001,20001,30001\n",
            encoding="utf-8",
        )
        cl_path = env.root / "UPDATELOG.md"
        cl_path.write_text("## v0.7.3 | 2026-12-31 | 测试\n- ok\n", encoding="utf-8")

        cfg = Settings(
            env_path=env_path,
            runtime_dir=env.root / "runtime",
            knowledge_db_path=env.root / "knowledge.db",
            changelog_path=cl_path,
        )
        replies: list[str] = []
        sql_log: list[str] = []

        async def _send_text(**kwargs: Any) -> str:
            replies.append(str(kwargs.get("text", "")))
            return str(len(replies))

        dummy_llm: Any = object()
        dummy_growth: Any = object()
        dummy_owner_memory: Any = object()

        async def _noop_flush(*_args: Any, **_kwargs: Any) -> None:
            return None

        handler = CommandHandler(
            cfg=cfg,
            memory=env.store,
            llm=dummy_llm,
            skills=SkillRegistry(),
            stickers=StickerManager(env.root / "stickers"),
            catchphrases=CatchphraseManager(env.root / "catchphrases.txt"),
            memes=MemeManager(env.root / "memes.txt"),
            foods=FoodLexiconManager(env.root / "foods.txt"),
            interjection=DynamicInterjectionTracker(),
            debouncer=MessageDebouncer(on_flush=_noop_flush, get_delay=lambda _sid: 0.0),
            actions=ActionRegistry(),
            growth=dummy_growth,
            owner_memory=dummy_owner_memory,
            changelog=ChangelogManager(cl_path),
            muted_sessions=set(),
            send_text=_send_text,
            get_runtime_stats=lambda: (0, 0),
            on_reply_increment=lambda: None,
        )

        env.store.db.conn.set_trace_callback(sql_log.append)
        try:
            yield _ApprovalHarness(
                handler=handler,
                store=env.store,
                replies=replies,
                sql_log=sql_log,
            )
        finally:
            env.store.db.conn.set_trace_callback(None)


class TestMemoryApprovalCommands(unittest.IsolatedAsyncioTestCase):
    async def test_permission_and_channel_matrix_executes_strictly_zero_sql(self) -> None:
        now_ts = int(time.time())
        with _build_harness() as harness:
            cid = harness.seed_needs_approval(now_ts=now_ts)
            all_forms = (
                "/记忆",
                "/记忆 待审",
                f"/记忆 通过 {cid}",
                f"/记忆 拒绝 {cid}",
                "/记忆待审",
                f"/记忆通过 {cid}",
                f"/记忆拒绝 {cid}",
                "暮暮 /记忆 待审",
                f"暮暮 /记忆通过 {cid}",
                f"暮暮 /记忆拒绝 {cid}",
            )

            # 即使 _build_single_speaker_card 被调用也会立即失败，验证路由严格前置
            with patch.object(
                harness.handler,
                "_build_single_speaker_card",
                side_effect=AssertionError("必须先于 SkillCommandContext / speaker_card 拦截"),
            ):
                # 1. 非主人（普通用户 / 仅管理员）在私聊与群聊均拒答且 0 SQL
                for uid in (USER_UID, ADMIN_UID):
                    for is_private in (True, False):
                        for raw_cmd in all_forms:
                            harness.clear()
                            handled = await harness.handler.handle(
                                harness.ctx(raw_cmd, uid=uid, is_private=is_private)
                            )
                            self.assertTrue(handled, f"未命中指令: {raw_cmd}")
                            self.assertEqual(
                                harness.sql_log,
                                [],
                                f"非主人越权触发了 SQL: uid={uid}, private={is_private}, cmd={raw_cmd}, sql={harness.sql_log}",
                            )
                            self.assertEqual(len(harness.replies), 1)
                            self.assertIn("只有主人本人", harness.replies[0])
                            self.assertNotIn(SENTINEL_CONTENT, harness.replies[0])

                # 2. 群聊中的主人必须被隐私拦截、0 SQL 且绝不泄露待审内容或数量
                for raw_cmd in all_forms:
                    harness.clear()
                    handled = await harness.handler.handle(
                        harness.ctx(raw_cmd, uid=OWNER_UID, is_private=False)
                    )
                    self.assertTrue(handled, f"未命中指令: {raw_cmd}")
                    self.assertEqual(
                        harness.sql_log,
                        [],
                        f"群聊主人触发了 SQL: cmd={raw_cmd}, sql={harness.sql_log}",
                    )
                    self.assertEqual(
                        harness.replies,
                        ["为保护记忆隐私，请私聊我执行记忆审批"],
                    )
                    self.assertNotIn(SENTINEL_CONTENT, harness.replies[0])

                # 3. 公域渠道（含主人身份）一律短路返回 False、0 回复、0 SQL
                for uid in (USER_UID, ADMIN_UID, OWNER_UID):
                    for is_private in (False, True):
                        for raw_cmd in all_forms:
                            harness.clear()
                            handled = await harness.handler.handle(
                                harness.ctx(
                                    raw_cmd,
                                    uid=uid,
                                    is_private=is_private,
                                    is_public=True,
                                )
                            )
                            self.assertFalse(handled, f"公域渠道不应处理指令: {raw_cmd}")
                            self.assertEqual(harness.replies, [])
                            self.assertEqual(
                                harness.sql_log,
                                [],
                                f"公域渠道触发了 SQL: cmd={raw_cmd}, sql={harness.sql_log}",
                            )

            # 候选状态全程未受影响
            cand = harness.store.living.get_candidate(cid)
            self.assertIsNotNone(cand)
            assert cand is not None
            self.assertEqual(cand.status, "needs_approval")

    async def test_owner_dm_list_shows_redacted_metadata_lazy_expires_and_matches_alias(
        self,
    ) -> None:
        base_ts = 1_800_000_000
        with _build_harness() as harness:
            # 空列表提示
            with patch("core.commands.memory_cmds.time.time", return_value=base_ts):
                self.assertTrue(await harness.handler.handle(harness.ctx("/记忆 待审")))
                self.assertIn("没有待审", harness.replies[-1])

            dm_cid = harness.seed_needs_approval(
                session_id=SENSITIVE_DM_SESSION,
                content="主人喜欢晚上喝无糖乌龙茶",
                category="preference",
                confidence=0.84,
                now_ts=base_ts,
                source_kind=CandidateSourceKind.USER_EXPLICIT,
                conflict_status=CandidateConflictStatus.POTENTIAL_CONFLICT,
                conflict_target_ids=(42,),
            )
            group_cid = harness.seed_needs_approval(
                session_id=GROUP_SESSION,
                content="大家约定周末去爬香山看日出",
                category="fact",
                confidence=0.68,
                now_ts=base_ts,
                source_kind=CandidateSourceKind.SUMMARY,
                conflict_status=CandidateConflictStatus.SUPERSEDED,
            )
            expired_cid = harness.seed_needs_approval(
                session_id=SENSITIVE_DM_SESSION,
                content="这条已过期的候选不应出现在列表中",
                category="fact",
                confidence=0.75,
                now_ts=base_ts,
                expires_at=base_ts + 3600,
                source_kind=CandidateSourceKind.INFERRED,
            )
            pending_cid = harness.store.living.upsert_memory_candidate(
                SENSITIVE_DM_SESSION,
                "仍在观察期的 pending 候选",
                category="fact",
                confidence=0.60,
                now_ts=base_ts,
            )
            assert pending_cid is not None

            # 前进 2 天 3 小时：expired_cid 过期，dm_cid / group_cid 剩余 4 天 21 小时
            query_ts = base_ts + 2 * 86400 + 3 * 3600
            with patch("core.commands.memory_cmds.time.time", return_value=query_ts):
                harness.clear()
                self.assertTrue(await harness.handler.handle(harness.ctx("/记忆 待审")))
                primary_reply = harness.replies[-1]

                harness.clear()
                self.assertTrue(await harness.handler.handle(harness.ctx("/记忆待审")))
                alias_reply = harness.replies[-1]

            self.assertEqual(primary_reply, alias_reply)
            self.assertIn(f"#{dm_cid}", primary_reply)
            self.assertIn("[preference]", primary_reply)
            self.assertIn("私聊", primary_reply)
            self.assertIn("来源:用户明说", primary_reply)
            self.assertIn("置信:0.84", primary_reply)
            self.assertIn("潜在冲突", primary_reply)
            self.assertIn("剩4天21小时", primary_reply)
            self.assertIn("主人喜欢晚上喝无糖乌龙茶", primary_reply)

            self.assertIn(f"#{group_cid}", primary_reply)
            self.assertIn("[fact]", primary_reply)
            self.assertIn("群聊", primary_reply)
            self.assertIn("来源:反思归纳", primary_reply)
            self.assertIn("置信:0.68", primary_reply)
            self.assertIn("已被替代", primary_reply)

            # 不泄露原始 QQ 号或群号，也不显示已过期与 pending 候选
            self.assertNotIn("778899", primary_reply)
            self.assertNotIn("665544", primary_reply)
            self.assertNotIn(f"#{expired_cid}", primary_reply)
            self.assertNotIn(f"#{pending_cid}", primary_reply)

            # 惰性过期落库且回收了过期候选元数据
            expired_row = harness.store.living.get_candidate(expired_cid)
            self.assertIsNotNone(expired_row)
            assert expired_row is not None
            self.assertEqual(expired_row.status, "expired")
            self.assertNotIn(
                expired_cid, harness.store.living.get_candidate_meta_map([expired_cid])
            )

    async def test_owner_dm_approve_promotes_idempotently_and_rejects_non_eligible_states(
        self,
    ) -> None:
        base_ts = 1_800_100_000
        with _build_harness() as harness:
            # 1. 正常待审通过（主入口）+ 重复通过（别名）幂等
            cid_ok = harness.seed_needs_approval(
                session_id=SENSITIVE_DM_SESSION,
                content=SENTINEL_CONTENT,
                category="preference",
                now_ts=base_ts,
            )
            with patch("core.commands.memory_cmds.time.time", return_value=base_ts + 60):
                harness.clear()
                self.assertTrue(await harness.handler.handle(harness.ctx(f"/记忆 通过 {cid_ok}")))
                self.assertIn("晋升为深层记忆", harness.replies[-1])

                deep_after_first = harness.store.living.get_active_deep_memories(
                    SENSITIVE_DM_SESSION, limit=10, now_ts=base_ts + 60
                )
                self.assertEqual(len(deep_after_first), 1)
                self.assertEqual(deep_after_first[0].content, SENTINEL_CONTENT)
                self.assertEqual(deep_after_first[0].source_candidate_id, cid_ok)
                self.assertNotIn(cid_ok, harness.store.living.get_candidate_meta_map([cid_ok]))

                # 重复审批（使用快捷别名）必须幂等，严禁重复写入 deep_memories
                harness.clear()
                self.assertTrue(await harness.handler.handle(harness.ctx(f"/记忆通过 {cid_ok}")))
                self.assertIn("已经通过", harness.replies[-1])
                deep_after_second = harness.store.living.get_active_deep_memories(
                    SENSITIVE_DM_SESSION, limit=10, now_ts=base_ts + 60
                )
                self.assertEqual(len(deep_after_second), 1)

            # 2. pending 候选不可被 /记忆 通过 绕过晋升
            pending_cid = harness.store.living.upsert_memory_candidate(
                SENSITIVE_DM_SESSION,
                "尚未巩固到待审的普通候选",
                category="fact",
                now_ts=base_ts,
            )
            assert pending_cid is not None
            with patch("core.commands.memory_cmds.time.time", return_value=base_ts + 60):
                harness.clear()
                self.assertTrue(
                    await harness.handler.handle(harness.ctx(f"/记忆 通过 {pending_cid}"))
                )
                self.assertIn("尚未进入待审队列", harness.replies[-1])
            pending_row = harness.store.living.get_candidate(pending_cid)
            assert pending_row is not None
            self.assertEqual(pending_row.status, "pending")

            # 3. 过期待审（审批时触发过期清理）不可晋升且回收元数据
            overdue_cid = harness.seed_needs_approval(
                session_id=SENSITIVE_DM_SESSION,
                content="到点过期的待审候选",
                now_ts=base_ts,
                expires_at=base_ts + 100,
            )
            with patch("core.commands.memory_cmds.time.time", return_value=base_ts + 200):
                harness.clear()
                self.assertTrue(
                    await harness.handler.handle(harness.ctx(f"/记忆通过 {overdue_cid}"))
                )
                self.assertIn("已到期失效", harness.replies[-1])
                # 再次审批已为 expired 状态，幂等提示
                self.assertTrue(
                    await harness.handler.handle(harness.ctx(f"/记忆 通过 {overdue_cid}"))
                )
                self.assertIn("已过期", harness.replies[-1])
            overdue_row = harness.store.living.get_candidate(overdue_cid)
            assert overdue_row is not None
            self.assertEqual(overdue_row.status, "expired")
            self.assertNotIn(
                overdue_cid, harness.store.living.get_candidate_meta_map([overdue_cid])
            )

            # 4. 命中墓碑的 needs_approval 不可晋升
            tomb_content = "被外部墓碑拦截的待审内容"
            tomb_cid = harness.seed_needs_approval(
                session_id=SENSITIVE_DM_SESSION,
                content=tomb_content,
                now_ts=base_ts,
            )
            harness.store.living.add_tombstone(
                "memory_candidates",
                str(tomb_cid),
                content_hash=compute_content_hash(tomb_content),
                reason="test_block",
                deleted_by="test",
                now_ts=base_ts + 10,
            )
            with patch("core.commands.memory_cmds.time.time", return_value=base_ts + 60):
                harness.clear()
                self.assertTrue(await harness.handler.handle(harness.ctx(f"/记忆 通过 {tomb_cid}")))
                self.assertIn("命中墓碑", harness.replies[-1])
            tomb_row = harness.store.living.get_candidate(tomb_cid)
            assert tomb_row is not None
            self.assertEqual(tomb_row.status, "rejected")

            # 5. 不存在的 ID 与非法 ID（非法 ID 0 SQL 且 0 DB 写）
            with patch("core.commands.memory_cmds.time.time", return_value=base_ts + 60):
                harness.clear()
                self.assertTrue(await harness.handler.handle(harness.ctx("/记忆 通过 999999")))
                self.assertIn("未找到", harness.replies[-1])

                for bad_cmd in (
                    "/记忆 通过",
                    "/记忆 通过 0",
                    "/记忆 通过 -3",
                    "/记忆 通过 abc",
                    "/记忆 通过 12 34",
                    "/记忆 通过 １２",
                    "/记忆通过",
                    "/记忆通过 #1",
                ):
                    harness.clear()
                    self.assertTrue(await harness.handler.handle(harness.ctx(bad_cmd)))
                    self.assertEqual(harness.sql_log, [], f"非法 ID 不应触发 SQL: {bad_cmd}")
                    self.assertIn("正整数ID", harness.replies[-1])

            # 总活跃深层记忆仍只有最初成功晋升的那 1 条
            all_deep = harness.store.living.get_active_deep_memories(
                SENSITIVE_DM_SESSION, limit=20, now_ts=base_ts + 200
            )
            self.assertEqual(len(all_deep), 1)

    async def test_owner_dm_reject_writes_tombstone_prevents_resurrection_and_is_idempotent(
        self,
    ) -> None:
        base_ts = 1_800_200_000
        with _build_harness() as harness:
            reject_text = "主人其实讨厌香菜和芹菜"
            cid = harness.seed_needs_approval(
                session_id=SENSITIVE_DM_SESSION,
                content=reject_text,
                category="preference",
                now_ts=base_ts,
            )

            with patch("core.commands.memory_cmds.time.time", return_value=base_ts + 60):
                harness.clear()
                self.assertTrue(await harness.handler.handle(harness.ctx(f"/记忆 拒绝 {cid}")))
                self.assertIn("已拒绝", harness.replies[-1])
                self.assertIn("墓碑", harness.replies[-1])

                row = harness.store.living.get_candidate(cid)
                assert row is not None
                self.assertEqual(row.status, "rejected")
                self.assertNotIn(cid, harness.store.living.get_candidate_meta_map([cid]))

                # 验证落墓碑（target_table='memory_candidates' + 非空 content_hash + deleted_by='owner_command'）
                tomb_rows = harness.store.db.conn.execute(
                    """
                    SELECT target_table, target_id, content_hash, deleted_by
                    FROM memory_tombstones
                    WHERE target_table = 'memory_candidates' AND target_id = ?
                    """,
                    (str(cid),),
                ).fetchall()
                self.assertEqual(len(tomb_rows), 1)
                self.assertEqual(tomb_rows[0]["content_hash"], compute_content_hash(reject_text))
                self.assertEqual(tomb_rows[0]["deleted_by"], "owner_command")

                # 相同内容（含空白变体）尝试重新入队必须被墓碑阻断防复活
                revived_exact = harness.store.living.upsert_memory_candidate(
                    SENSITIVE_DM_SESSION,
                    reject_text,
                    category="preference",
                    now_ts=base_ts + 120,
                )
                revived_variant = harness.store.living.upsert_memory_candidate(
                    GROUP_SESSION,
                    f"  {reject_text}  ",
                    category="fact",
                    now_ts=base_ts + 121,
                )
                self.assertIsNone(revived_exact)
                self.assertIsNone(revived_variant)

                # 重复拒绝（别名）幂等，不重复写墓碑
                harness.clear()
                self.assertTrue(await harness.handler.handle(harness.ctx(f"/记忆拒绝 {cid}")))
                self.assertIn("此前已被拒绝", harness.replies[-1])
                tomb_count_after = harness.store.db.conn.execute(
                    "SELECT COUNT(*) AS cnt FROM memory_tombstones WHERE target_table = 'memory_candidates' AND target_id = ?",
                    (str(cid),),
                ).fetchone()["cnt"]
                self.assertEqual(tomb_count_after, 1)

                # 已拒绝候选再尝试 /记忆 通过 必须幂等拒绝，0 深层记忆生成
                harness.clear()
                self.assertTrue(await harness.handler.handle(harness.ctx(f"/记忆 通过 {cid}")))
                self.assertIn("此前已被拒绝", harness.replies[-1])

                # pending 候选不可被 /记忆 拒绝 越界修改
                pending_cid = harness.store.living.upsert_memory_candidate(
                    SENSITIVE_DM_SESSION,
                    "仅处于 pending 的候选内容",
                    now_ts=base_ts + 130,
                )
                assert pending_cid is not None
                harness.clear()
                self.assertTrue(
                    await harness.handler.handle(harness.ctx(f"/记忆 拒绝 {pending_cid}"))
                )
                self.assertIn("尚未进入待审队列", harness.replies[-1])
                pending_after = harness.store.living.get_candidate(pending_cid)
                assert pending_after is not None
                self.assertEqual(pending_after.status, "pending")

                # 已晋升候选再调用 /记忆 拒绝 保持幂等保护
                approved_cid = harness.seed_needs_approval(
                    session_id=SENSITIVE_DM_SESSION,
                    content="已经审批通过的稳定事实",
                    now_ts=base_ts + 140,
                )
                self.assertTrue(
                    await harness.handler.handle(harness.ctx(f"/记忆通过 {approved_cid}"))
                )
                harness.clear()
                self.assertTrue(
                    await harness.handler.handle(harness.ctx(f"/记忆 拒绝 {approved_cid}"))
                )
                self.assertIn("已晋升", harness.replies[-1])

                # 非法 ID 拒绝 0 SQL
                harness.clear()
                self.assertTrue(await harness.handler.handle(harness.ctx("/记忆拒绝 -9")))
                self.assertEqual(harness.sql_log, [])
                self.assertIn("正整数ID", harness.replies[-1])

    async def test_redacted_info_audit_logs_contain_structured_fields_and_zero_pii(self) -> None:
        base_ts = 1_800_300_000
        bad_secret_arg = "非法输入含隐私_99887766"
        with _build_harness() as harness:
            cid_approve = harness.seed_needs_approval(
                session_id=SENSITIVE_DM_SESSION,
                content=SENTINEL_CONTENT,
                now_ts=base_ts,
            )
            cid_reject = harness.seed_needs_approval(
                session_id=GROUP_SESSION,
                content=f"{SENTINEL_CONTENT}_拒绝分支",
                now_ts=base_ts,
            )

            with (
                patch("core.commands.memory_cmds.time.time", return_value=base_ts + 30),
                self.assertLogs("core.commands.memory_cmds", level="INFO") as cm,
            ):
                await harness.handler.handle(harness.ctx(f"/记忆 通过 {cid_approve}"))
                await harness.handler.handle(harness.ctx(f"/记忆通过 {cid_approve}"))
                await harness.handler.handle(harness.ctx(f"/记忆 拒绝 {cid_reject}"))
                await harness.handler.handle(harness.ctx(f"/记忆拒绝 {cid_reject}"))
                await harness.handler.handle(harness.ctx(f"/记忆 通过 {bad_secret_arg}"))
                await harness.handler.handle(harness.ctx("/记忆 拒绝 888888"))

            self.assertEqual(len(cm.output), 6)
            joined = "\n".join(cm.output)

            # 必须包含脱敏结构字段与核心状态
            for required_token in (
                "memory_approval_audit",
                "action=approve",
                "action=reject",
                f"candidate_id={cid_approve}",
                f"candidate_id={cid_reject}",
                "result=approved",
                "result=already_promoted",
                "result=rejected",
                "result=already_rejected",
                "result=invalid_id",
                "result=not_found",
                "prev_status=needs_approval",
                "prev_status=promoted",
                "prev_status=rejected",
                "deep_id=",
            ):
                self.assertIn(required_token, joined)

            # 绝不能出现正文、昵称、QQ 号、群号或原始非法参数
            for forbidden in (
                SENTINEL_CONTENT,
                SENTINEL_NICKNAME,
                "10001",
                "778899",
                "665544",
                bad_secret_arg,
            ):
                self.assertNotIn(forbidden, joined)

    async def test_help_admin_owner_only_and_no_conflict_with_owner_memory(self) -> None:
        with _build_harness() as harness:
            # 1. 裸 /记忆 与未知子命令返回用法提示且 0 SQL
            for cmd in ("/记忆", "/记忆 未知子命令"):
                harness.clear()
                self.assertTrue(await harness.handler.handle(harness.ctx(cmd)))
                self.assertEqual(harness.sql_log, [])
                self.assertIn("/记忆 待审", harness.replies[-1])

            # 2. 不劫持既有 /主人记忆 指令
            harness.clear()
            self.assertTrue(
                await harness.handler.handle(harness.ctx("/主人记忆 记 喜欢喝抹茶拿铁"))
            )
            self.assertIn("牢记在心啦主人喵", harness.replies[-1])
            self.assertEqual(harness.store.count_owner_memories([OWNER_UID]), 1)

            # 3. /帮助 管理 仅对主人展示精简单行 /记忆 待审|通过|拒绝，不平铺快捷别名
            harness.clear()
            self.assertTrue(
                await harness.handler.handle(
                    harness.ctx("/帮助 管理", uid=OWNER_UID, is_private=True)
                )
            )
            owner_help = harness.replies[-1]
            self.assertIn("/记忆 待审|通过|拒绝", owner_help)
            for shortcut in ("/记忆待审", "/记忆通过", "/记忆拒绝"):
                self.assertNotIn(shortcut, owner_help)

            # 非主人管理员看不到 /记忆 审批与 /主人记忆
            harness.clear()
            self.assertTrue(
                await harness.handler.handle(
                    harness.ctx("/帮助 管理", uid=ADMIN_UID, is_private=True)
                )
            )
            admin_help = harness.replies[-1]
            self.assertIn("/白名单", admin_help)
            self.assertNotIn("/记忆", admin_help)
            self.assertNotIn("/主人记忆", admin_help)

            # 普通用户与公域渠道不可见
            harness.clear()
            self.assertTrue(
                await harness.handler.handle(
                    harness.ctx("/帮助 管理", uid=USER_UID, is_private=True)
                )
            )
            self.assertIn("管理员", harness.replies[-1])
            self.assertNotIn("/记忆", harness.replies[-1])

            harness.clear()
            self.assertFalse(
                await harness.handler.handle(
                    harness.ctx("/帮助 管理", uid=OWNER_UID, is_private=False, is_public=True)
                )
            )
            self.assertEqual(harness.sql_log, [])
            self.assertEqual(harness.replies, [])

    async def test_ttl_formatting_boundary_under_one_day_and_no_expiry(self) -> None:
        base_ts = 1_800_400_000
        with _build_harness() as harness:
            cid_hours = harness.seed_needs_approval(
                session_id=SENSITIVE_DM_SESSION,
                content="只剩几小时过期的候选",
                now_ts=base_ts,
                expires_at=base_ts + 5 * 3600 + 120,
            )
            cid_full = harness.seed_needs_approval(
                session_id=SENSITIVE_DM_SESSION,
                content="满七天待审的候选",
                now_ts=base_ts,
            )
            with patch("core.commands.memory_cmds.time.time", return_value=base_ts):
                harness.clear()
                self.assertTrue(await harness.handler.handle(harness.ctx("/记忆 待审")))
                reply = harness.replies[-1]
            self.assertIn(f"#{cid_hours}", reply)
            self.assertIn("剩5小时", reply)
            self.assertIn(f"#{cid_full}", reply)
            self.assertIn(f"剩{NEEDS_APPROVAL_TTL_SECONDS // 86400}天", reply)

    async def test_owner_dm_reject_overdue_needs_approval_expires_without_tombstone(self) -> None:
        base_ts = 1_800_500_000
        overdue_content = "到点过期但尚未列表清扫的待审内容"
        with _build_harness() as harness:
            cid = harness.seed_needs_approval(
                session_id=SENSITIVE_DM_SESSION,
                content=overdue_content,
                category="fact",
                now_ts=base_ts,
                expires_at=base_ts + 100,
            )
            self.assertIn(cid, harness.store.living.get_candidate_meta_map([cid]))

            # 不先调用 /记忆 待审，直接在过期后执行 /记忆 拒绝 <cid>
            with (
                patch("core.commands.memory_cmds.time.time", return_value=base_ts + 200),
                self.assertLogs("core.commands.memory_cmds", level="INFO") as cm,
            ):
                harness.clear()
                self.assertTrue(await harness.handler.handle(harness.ctx(f"/记忆 拒绝 {cid}")))
                self.assertIn("已到期失效", harness.replies[-1])

                # 重复拒绝应幂等返回已过期，且全程 0 墓碑
                harness.clear()
                self.assertTrue(await harness.handler.handle(harness.ctx(f"/记忆拒绝 {cid}")))
                self.assertIn("已过期", harness.replies[-1])

            refreshed = harness.store.living.get_candidate(cid)
            self.assertIsNotNone(refreshed)
            assert refreshed is not None
            self.assertEqual(refreshed.status, "expired")
            self.assertNotIn(cid, harness.store.living.get_candidate_meta_map([cid]))

            tomb_count = harness.store.db.conn.execute(
                "SELECT COUNT(*) AS cnt FROM memory_tombstones"
            ).fetchone()["cnt"]
            self.assertEqual(tomb_count, 0)

            self.assertEqual(len(cm.output), 2)
            self.assertIn(
                f"memory_approval_audit action=reject candidate_id={cid} result=expired prev_status=needs_approval deep_id=None",
                cm.output[0],
            )
            self.assertIn(
                f"memory_approval_audit action=reject candidate_id={cid} result=already_expired prev_status=expired deep_id=None",
                cm.output[1],
            )
            self.assertNotIn(overdue_content, "\n".join(cm.output))

            # 未被永久落墓碑，相同内容后续仍可重新进入候选队列
            recreated_id = harness.store.living.upsert_memory_candidate(
                SENSITIVE_DM_SESSION,
                overdue_content,
                category="fact",
                now_ts=base_ts + 260,
            )
            self.assertIsNotNone(recreated_id)
            assert recreated_id is not None
            self.assertNotEqual(recreated_id, cid)

    async def test_oversized_int64_candidate_id_rejected_with_zero_sql(self) -> None:
        oversized_ids = (str(1 << 63), "99999999999999999999999999")
        with _build_harness() as harness:
            with self.assertLogs("core.commands.memory_cmds", level="INFO") as cm:
                for raw_id in oversized_ids:
                    for raw_cmd in (
                        f"/记忆 通过 {raw_id}",
                        f"/记忆通过 {raw_id}",
                        f"/记忆 拒绝 {raw_id}",
                        f"/记忆拒绝 {raw_id}",
                    ):
                        harness.clear()
                        self.assertTrue(await harness.handler.handle(harness.ctx(raw_cmd)))
                        self.assertEqual(
                            harness.sql_log,
                            [],
                            f"超 int64 范围 ID 不应触发 SQL: {raw_cmd}",
                        )
                        self.assertIn("正整数ID", harness.replies[-1])
            self.assertEqual(len(cm.output), 8)
            for line in cm.output:
                self.assertIn("candidate_id=None result=invalid_id prev_status=none", line)
                for raw_id in oversized_ids:
                    self.assertNotIn(raw_id, line)


if __name__ == "__main__":
    unittest.main()
