"""`ExecutionRequest` 与 `ExecutionGuard` 8 步统一工具能力门禁离线单测。"""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any, cast

import tests  # noqa: F401
from core.execution_guard import (
    DEFAULT_TOOL_POLICIES,
    ArgRule,
    ExecutionGuard,
    ExecutionRequest,
    ToolCapability,
    ToolPolicySpec,
)
from core.memory import MemoryStore
from core.memory.runtime_state_store import OutboundIntentStatus
from core.protocol import (
    ChannelProfile,
    InteractionMode,
    MemoryReadScope,
    MemoryWriteScope,
    SessionScope,
)


def _qq_group_scope(session_id: str = "qq:group:10001") -> SessionScope:
    return SessionScope(
        platform="qq",
        session_id=session_id,
        target_id=session_id.rsplit(":", 1)[-1],
        is_private=False,
        is_public_channel=False,
    )


def _qq_group_profile() -> ChannelProfile:
    return ChannelProfile(
        interaction_mode=InteractionMode.REALTIME_GROUP,
        supports_stickers=True,
        allow_proactive=True,
        memory_read_scope=MemoryReadScope.SCOPE_ONLY,
        memory_write_scope=MemoryWriteScope.SCOPE_ONLY,
    )


def _qq_private_scope(user_raw: str = "20001") -> SessionScope:
    return SessionScope(
        platform="qq",
        session_id=f"qq:dm:{user_raw}",
        target_id=user_raw,
        is_private=True,
        is_public_channel=False,
    )


def _qq_private_profile() -> ChannelProfile:
    return ChannelProfile(
        interaction_mode=InteractionMode.PRIVATE_IM,
        supports_stickers=True,
        allow_proactive=True,
        memory_read_scope=MemoryReadScope.FULL_PRIVATE,
        memory_write_scope=MemoryWriteScope.FULL_PRIVATE,
    )


class _SimpleIntentRepo:
    def __init__(self) -> None:
        self.records: dict[str, str] = {}
        self.acquire_calls: int = 0

    def try_acquire(self, intent_key: str, platform: str, session_id: str) -> bool:
        del platform, session_id
        self.acquire_calls += 1
        if intent_key in self.records:
            return False
        self.records[intent_key] = "pending"
        return True

    def mark_sent(self, intent_key: str) -> None:
        self.records[intent_key] = "sent"

    def mark_failed(self, intent_key: str, error_category: str) -> None:
        self.records[intent_key] = f"failed:{error_category}"


class TestExecutionGuard(unittest.IsolatedAsyncioTestCase):
    def test_default_policy_table_locks_all_five_existing_ai_tools(self) -> None:
        self.assertEqual(
            set(DEFAULT_TOOL_POLICIES.keys()),
            {
                "recall_member",
                "search_memory",
                "search_knowledge",
                "feed_bot",
                "trigger_action_sticker",
            },
        )
        self.assertFalse(DEFAULT_TOOL_POLICIES["recall_member"].has_side_effect)
        self.assertFalse(DEFAULT_TOOL_POLICIES["search_memory"].has_side_effect)
        self.assertFalse(DEFAULT_TOOL_POLICIES["search_knowledge"].has_side_effect)
        self.assertTrue(DEFAULT_TOOL_POLICIES["feed_bot"].has_side_effect)
        self.assertTrue(DEFAULT_TOOL_POLICIES["trigger_action_sticker"].has_side_effect)

    def test_execution_request_deeply_freezes_sanitized_args(self) -> None:
        guard = ExecutionGuard()
        req = guard.build_request(
            tool_name="search_memory",
            args={"query": "猫猫", "nested": {"k": [1, 2]}},
            scope=_qq_group_scope(),
            channel_profile=_qq_group_profile(),
            actor_user_id="qq:user:20001",
        )
        with self.assertRaises(FrozenInstanceError):
            cast(Any, req).has_side_effect = True
        with self.assertRaises(TypeError):
            cast(Any, req.sanitized_args)["query"] = "mutated"
        with self.assertRaises(TypeError):
            cast(Any, req.sanitized_args["nested"])["k"] = "mutated"
        self.assertIsInstance(req.sanitized_args["nested"]["k"], tuple)

    async def test_step1_blocks_muted_and_public_channels_including_contradictory_profile(
        self,
    ) -> None:
        called = 0

        async def fake_exec(name: str, args: dict[str, Any]) -> dict[str, Any]:
            nonlocal called
            del name, args
            called += 1
            return {"ok": True}

        muted_guard = ExecutionGuard(is_muted=lambda _sid: True)
        req = muted_guard.build_request(
            tool_name="search_memory",
            args={"query": "你好"},
            scope=_qq_group_scope(),
            channel_profile=_qq_group_profile(),
            actor_user_id="qq:user:20001",
        )
        res_muted = await muted_guard.execute(req, executor=fake_exec)
        self.assertFalse(res_muted.ok)
        self.assertEqual(res_muted.error, "session_muted")

        guard = ExecutionGuard()
        # 1) 显式 is_public_channel=True
        pub_scope = SessionScope(
            platform="qq",
            session_id="qq:group:10001",
            target_id="10001",
            is_private=False,
            is_public_channel=True,
        )
        req_pub = guard.build_request(
            tool_name="search_memory",
            args={"query": "你好"},
            scope=pub_scope,
            channel_profile=_qq_group_profile(),
            actor_user_id="qq:user:20001",
        )
        self.assertEqual(
            (await guard.execute(req_pub, executor=fake_exec)).error,
            "public_channel_forbidden",
        )

        # 2) 矛盾输入：scope.is_public_channel=False 但 ChannelProfile 为 PUBLIC_READONLY / PASSIVE_CONSUME
        for mode in (InteractionMode.PUBLIC_COMMENT, InteractionMode.PASSIVE_CONSUME):
            contradictory_profile = ChannelProfile(
                interaction_mode=mode,
                supports_stickers=False,
                allow_proactive=False,
                memory_read_scope=MemoryReadScope.PUBLIC_READONLY,
                memory_write_scope=MemoryWriteScope.EXPERIENCE_ONLY,
            )
            req_contra = guard.build_request(
                tool_name="search_memory",
                args={"query": "你好"},
                scope=_qq_group_scope(),
                channel_profile=contradictory_profile,
                actor_user_id="qq:user:20001",
            )
            self.assertEqual(
                (await guard.execute(req_contra, executor=fake_exec)).error,
                "public_channel_forbidden",
            )
        self.assertEqual(called, 0)

    async def test_step2_and_step3_platform_unknown_tool_corrupt_policy_and_policy_mismatch(
        self,
    ) -> None:
        called = 0

        async def fake_exec(name: str, args: dict[str, Any]) -> dict[str, Any]:
            nonlocal called
            del name, args
            called += 1
            return {"ok": True}

        guard = ExecutionGuard(outbound_intents=_SimpleIntentRepo())

        # Step 2: 非允许平台
        discord_scope = SessionScope(
            platform="discord",
            session_id="discord:group:1",
            target_id="1",
            is_private=False,
            is_public_channel=False,
        )
        req_plat = guard.build_request(
            tool_name="search_memory",
            args={"query": "test"},
            scope=discord_scope,
            channel_profile=_qq_group_profile(),
            actor_user_id="discord:user:1",
        )
        self.assertEqual(
            (await guard.execute(req_plat, executor=fake_exec)).error,
            "platform_not_allowed",
        )

        # Step 3a: 未知工具 fail-closed
        req_unknown = guard.build_request(
            tool_name="exec_shell",
            args={"cmd": "whoami"},
            scope=_qq_group_scope(),
            channel_profile=_qq_group_profile(),
            actor_user_id="qq:user:20001",
        )
        self.assertEqual(
            (await guard.execute(req_unknown, executor=fake_exec)).error,
            "unknown_tool",
        )

        # Step 3b: 伪造 has_side_effect=False 绕过副作用工具 -> policy_mismatch
        forged_side_effect = ExecutionRequest(
            request_id="req-forged-1",
            tool_name="feed_bot",
            capability=ToolCapability.MUTATE_STATE,
            scope=_qq_group_scope(),
            channel_profile=_qq_group_profile(),
            actor_user_id="qq:user:20001",
            target_session_id="qq:group:10001",
            sanitized_args={"food_name": "小鱼干"},
            has_side_effect=False,
            idempotency_key="k1",
        )
        self.assertEqual(
            (await guard.execute(forged_side_effect, executor=fake_exec)).error,
            "policy_mismatch",
        )

        # Step 3b: 篡改 capability -> policy_mismatch
        forged_cap = ExecutionRequest(
            request_id="req-forged-2",
            tool_name="trigger_action_sticker",
            capability=ToolCapability.READ_MEMORY,
            scope=_qq_group_scope(),
            channel_profile=_qq_group_profile(),
            actor_user_id="qq:user:20001",
            target_session_id="qq:group:10001",
            sanitized_args={"action_name": "攻击"},
            has_side_effect=True,
            idempotency_key="k2",
        )
        self.assertEqual(
            (await guard.execute(forged_cap, executor=fake_exec)).error,
            "policy_mismatch",
        )

        # Step 3c: 损坏策略表 / 空策略表 fail-closed
        for bad_policies in (
            None,
            {},
            {"feed_bot": cast(Any, "not_a_spec")},
            {
                "feed_bot": ToolPolicySpec(
                    tool_name="wrong_name",
                    capability=ToolCapability.MUTATE_STATE,
                    allowed_platforms=frozenset({"qq"}),
                )
            },
            {
                "feed_bot": ToolPolicySpec(
                    tool_name="feed_bot",
                    capability=ToolCapability.MUTATE_STATE,
                    allowed_platforms=frozenset(),
                )
            },
        ):
            corrupt_guard = ExecutionGuard(policies=bad_policies)
            req_corrupt = ExecutionRequest(
                request_id="req-c",
                tool_name="feed_bot",
                capability=ToolCapability.MUTATE_STATE,
                scope=_qq_group_scope(),
                channel_profile=_qq_group_profile(),
                actor_user_id="qq:user:20001",
                target_session_id="qq:group:10001",
                sanitized_args={"food_name": "小鱼干"},
                has_side_effect=True,
                idempotency_key="kc",
            )
            self.assertEqual(
                (await corrupt_guard.execute(req_corrupt, executor=fake_exec)).error,
                "policy_invalid",
            )
        self.assertEqual(called, 0)

    async def test_step4_target_session_allowlist_and_target_field_anti_escalation(self) -> None:
        called = 0

        async def fake_exec(name: str, args: dict[str, Any]) -> dict[str, Any]:
            nonlocal called
            del name, args
            called += 1
            return {"ok": True}

        repo = _SimpleIntentRepo()
        guard = ExecutionGuard(
            outbound_intents=repo,
            allowed_groups={"qq:group:10001"},
            allowed_private_users={"qq:user:20001"},
            cooldown_seconds=0.0,
        )

        # 跨会话篡改 target_session_id
        req_cross = guard.build_request(
            tool_name="search_memory",
            args={"query": "猫猫"},
            scope=_qq_group_scope("qq:group:10001"),
            channel_profile=_qq_group_profile(),
            actor_user_id="qq:user:20001",
            target_session_id="qq:group:99999",
        )
        self.assertEqual(
            (await guard.execute(req_cross, executor=fake_exec)).error,
            "target_session_mismatch",
        )

        # 不在群白名单
        req_not_allowed_group = guard.build_request(
            tool_name="search_memory",
            args={"query": "猫猫"},
            scope=_qq_group_scope("qq:group:22222"),
            channel_profile=_qq_group_profile(),
            actor_user_id="qq:user:20001",
        )
        self.assertEqual(
            (await guard.execute(req_not_allowed_group, executor=fake_exec)).error,
            "target_not_allowed",
        )

        # 不在私聊白名单
        req_not_allowed_dm = guard.build_request(
            tool_name="search_memory",
            args={"query": "猫猫"},
            scope=_qq_private_scope("99999"),
            channel_profile=_qq_private_profile(),
            actor_user_id="qq:user:99999",
        )
        self.assertEqual(
            (await guard.execute(req_not_allowed_dm, executor=fake_exec)).error,
            "target_not_allowed",
        )

        # target_qq 指向 self_id / 跨平台 / 群命名空间 / 注入字符一律拦截
        for bad_target in (
            "qq:user:88888",
            "88888",
            "bilibili:user:12345",
            "qq:group:10001",
            "12345; rm -rf /",
        ):
            req_bad_target = guard.build_request(
                tool_name="trigger_action_sticker",
                args={"action_name": "攻击", "target_qq": bad_target},
                scope=_qq_group_scope("qq:group:10001"),
                channel_profile=_qq_group_profile(),
                actor_user_id="qq:user:20001",
            )
            self.assertEqual(
                (
                    await guard.execute(req_bad_target, executor=fake_exec, self_id="qq:user:88888")
                ).error,
                "target_forbidden",
            )
        self.assertEqual(called, 0)
        self.assertEqual(repo.acquire_calls, 0)

    async def test_step5_per_turn_quota_and_side_effect_cooldown(self) -> None:
        now = 100.0
        repo = _SimpleIntentRepo()
        guard = ExecutionGuard(
            outbound_intents=repo,
            max_calls_per_turn=2,
            cooldown_seconds=5.0,
            clock=lambda: now,
        )

        async def ok_exec(name: str, args: dict[str, Any]) -> dict[str, Any]:
            return {"ok": True, "tool": name, "args": args}

        # 只读工具不受副作用冷却约束，但受单轮 2 次上限限制
        for idx in range(2):
            req = guard.build_request(
                tool_name="search_memory",
                args={"query": f"q{idx}"},
                scope=_qq_group_scope(),
                channel_profile=_qq_group_profile(),
                actor_user_id="qq:user:20001",
            )
            res = await guard.execute(req, executor=ok_exec, turn_id="turn-1")
            self.assertTrue(res.ok)
        req_3rd = guard.build_request(
            tool_name="search_knowledge",
            args={"query": "q3"},
            scope=_qq_group_scope(),
            channel_profile=_qq_group_profile(),
            actor_user_id="qq:user:20001",
        )
        self.assertEqual(
            (await guard.execute(req_3rd, executor=ok_exec, turn_id="turn-1")).error,
            "turn_quota_exceeded",
        )
        # 只读工具绝不占用 outbound_intents
        self.assertEqual(repo.acquire_calls, 0)

        # 副作用工具受冷却保护
        req_feed1 = guard.build_request(
            tool_name="feed_bot",
            args={"food_name": "小鱼干"},
            scope=_qq_group_scope(),
            channel_profile=_qq_group_profile(),
            actor_user_id="qq:user:20001",
            idempotency_key="feed-1",
        )
        self.assertTrue((await guard.execute(req_feed1, executor=ok_exec, turn_id="turn-2")).ok)

        now = 102.0
        req_feed2 = guard.build_request(
            tool_name="feed_bot",
            args={"food_name": "奶茶"},
            scope=_qq_group_scope(),
            channel_profile=_qq_group_profile(),
            actor_user_id="qq:user:20001",
            idempotency_key="feed-2",
        )
        self.assertEqual(
            (await guard.execute(req_feed2, executor=ok_exec, turn_id="turn-3")).error,
            "cooldown_active",
        )

        # 冷却结束后放行
        now = 106.0
        self.assertTrue((await guard.execute(req_feed2, executor=ok_exec, turn_id="turn-4")).ok)

    async def test_step6_strict_arg_schema_sanitization_drops_unknown_and_rejects_bad_types(
        self,
    ) -> None:
        received: list[dict[str, Any]] = []

        async def capture_exec(name: str, args: dict[str, Any]) -> dict[str, Any]:
            del name
            received.append(args)
            return {"ok": True}

        custom_policies = {
            **dict(DEFAULT_TOOL_POLICIES),
            "typed_tool": ToolPolicySpec(
                tool_name="typed_tool",
                capability=ToolCapability.READ_MEMORY,
                allowed_platforms=frozenset({"qq"}),
                has_side_effect=False,
                arg_rules=(
                    ArgRule(name="count", required=True, expected_type="int", max_length=0),
                    ArgRule(name="flag", required=False, expected_type="bool", max_length=0),
                ),
            ),
        }
        guard = ExecutionGuard(policies=custom_policies, max_calls_per_turn=5)

        # 1) 拒绝 bool 冒充 int
        req_bool_int = guard.build_request(
            tool_name="typed_tool",
            args={"count": True},
            scope=_qq_group_scope(),
            channel_profile=_qq_group_profile(),
            actor_user_id="qq:user:20001",
        )
        self.assertEqual(
            (await guard.execute(req_bool_int, executor=capture_exec)).error,
            "invalid_arguments",
        )

        # 2) 必填缺失 / 非法枚举 / 超长 / 路径穿越 -> invalid_arguments
        invalid_cases: tuple[tuple[str, dict[str, Any]], ...] = (
            ("search_memory", {}),
            ("search_memory", {"query": "   \x00\x07  "}),
            ("search_memory", {"query": "猫猫", "scope": "admin_secret"}),
            ("search_memory", {"query": "a" * 201}),
            ("search_knowledge", {"query": "../../etc/passwd"}),
            ("search_knowledge", {"query": ".."}),
            ("search_knowledge", {"query": "%2e%2e/secret"}),
        )
        for tool_name, bad_args in invalid_cases:
            req = guard.build_request(
                tool_name=tool_name,
                args=bad_args,
                scope=_qq_group_scope(),
                channel_profile=_qq_group_profile(),
                actor_user_id="qq:user:20001",
            )
            self.assertEqual(
                (await guard.execute(req, executor=capture_exec)).error,
                "invalid_arguments",
            )
        self.assertEqual(received, [])

        # 3) 合法参数：丢弃未知键、剥离控制字符、保留允许斜杠（非穿越）
        req_ok = guard.build_request(
            tool_name="search_memory",
            args={
                "query": "星际公民 4.0/4.1\x00\x07 对比",
                "scope": "owner",
                "injected_extra": "should_be_dropped",
            },
            scope=_qq_group_scope(),
            channel_profile=_qq_group_profile(),
            actor_user_id="qq:user:20001",
        )
        res = await guard.execute(req_ok, executor=capture_exec)
        self.assertTrue(res.ok)
        self.assertEqual(
            received,
            [{"query": "星际公民 4.0/4.1 对比", "scope": "owner"}],
        )

    async def test_step7_and_step8_real_sqlite_outbound_intents_idempotency_and_sanitized_failure(
        self,
    ) -> None:
        # 1) 缺失 outbound_intents 仓储时，副作用工具必须 fail-closed
        called = 0

        async def ok_exec(name: str, args: dict[str, Any]) -> dict[str, Any]:
            nonlocal called
            del name, args
            called += 1
            return {"ok": True, "message_id": "msg-1"}

        no_repo_guard = ExecutionGuard(outbound_intents=None, cooldown_seconds=0.0)
        req_no_repo = no_repo_guard.build_request(
            tool_name="feed_bot",
            args={"food_name": "小鱼干"},
            scope=_qq_group_scope(),
            channel_profile=_qq_group_profile(),
            actor_user_id="qq:user:20001",
            idempotency_key="intent-no-repo",
        )
        self.assertEqual(
            (await no_repo_guard.execute(req_no_repo, executor=ok_exec)).error,
            "outbound_intents_unavailable",
        )
        self.assertEqual(called, 0)

        # 2) 对接真实 SQLite RuntimeStateRepository：预占 -> sent、重复键拦截、失败标 failed + 脱敏
        with tempfile.TemporaryDirectory() as td:
            store = MemoryStore(Path(td) / "memory.db")
            try:
                guard = ExecutionGuard(
                    outbound_intents=store.runtime_state,
                    cooldown_seconds=0.0,
                    max_calls_per_turn=5,
                )

                # 成功执行 -> SENT
                req_ok = guard.build_request(
                    tool_name="feed_bot",
                    args={"food_name": "小鱼干"},
                    scope=_qq_group_scope(),
                    channel_profile=_qq_group_profile(),
                    actor_user_id="qq:user:20001",
                    idempotency_key="tool:qq:feed_bot:ok1",
                )
                res_ok = await guard.execute(req_ok, executor=ok_exec, turn_id="t1")
                self.assertTrue(res_ok.ok)
                saved = store.runtime_state.get_outbound_intent("tool:qq:feed_bot:ok1")
                self.assertIsNotNone(saved)
                assert saved is not None
                self.assertEqual(saved.status, OutboundIntentStatus.SENT)
                self.assertEqual(saved.external_ref, "msg-1")

                # 重复幂等键防重发 -> duplicate_intent
                res_dup = await guard.execute(req_ok, executor=ok_exec, turn_id="t2")
                self.assertFalse(res_dup.ok)
                self.assertEqual(res_dup.error, "duplicate_intent")
                self.assertEqual(called, 1)

                # 执行抛出带敏感凭据异常 -> 脱敏失败并标 FAILED
                async def failing_exec(name: str, args: dict[str, Any]) -> dict[str, Any]:
                    del name, args
                    raise RuntimeError("boom api_key=sk-secret-9999 cookie=SESSDATA=abc")

                req_fail = guard.build_request(
                    tool_name="trigger_action_sticker",
                    args={"action_name": "攻击", "target_qq": "qq:user:30001"},
                    scope=_qq_group_scope(),
                    channel_profile=_qq_group_profile(),
                    actor_user_id="qq:user:20001",
                    idempotency_key="tool:qq:sticker:fail1",
                )
                res_fail = await guard.execute(req_fail, executor=failing_exec, turn_id="t3")
                self.assertFalse(res_fail.ok)
                self.assertIsNotNone(res_fail.error)
                assert res_fail.error is not None
                self.assertNotIn("sk-secret-9999", res_fail.error)
                self.assertNotIn("SESSDATA=abc", res_fail.error)
                failed_intent = store.runtime_state.get_outbound_intent("tool:qq:sticker:fail1")
                self.assertIsNotNone(failed_intent)
                assert failed_intent is not None
                self.assertEqual(failed_intent.status, OutboundIntentStatus.FAILED)
                self.assertNotIn("sk-secret-9999", failed_intent.error_category)
            finally:
                store.close()

    async def test_p1_hardening_public_side_effect_spoofed_actor_target_revalidation_and_concurrent_race(
        self,
    ) -> None:
        called = 0

        async def ok_exec(name: str, args: dict[str, Any]) -> dict[str, Any]:
            nonlocal called
            del name, args
            called += 1
            return {"ok": True}

        # 1) 即使自定义策略将 allow_public_channel=True 与 has_side_effect=True 同时开启，公域仍无条件拒绝副作用
        permissive_side_effect_policies = {
            **dict(DEFAULT_TOOL_POLICIES),
            "feed_bot": ToolPolicySpec(
                tool_name="feed_bot",
                capability=ToolCapability.MUTATE_STATE,
                allowed_platforms=frozenset({"qq"}),
                allow_public_channel=True,
                has_side_effect=True,
                arg_rules=(
                    ArgRule(name="food_name", required=True, expected_type="str", max_length=32),
                ),
            ),
        }
        pub_guard = ExecutionGuard(
            policies=permissive_side_effect_policies,
            outbound_intents=_SimpleIntentRepo(),
        )
        pub_scope = SessionScope(
            platform="qq",
            session_id="qq:group:10001",
            target_id="10001",
            is_private=False,
            is_public_channel=True,
        )
        req_pub_se = pub_guard.build_request(
            tool_name="feed_bot",
            args={"food_name": "小鱼干"},
            scope=pub_scope,
            channel_profile=_qq_group_profile(),
            actor_user_id="qq:user:20001",
            idempotency_key="pub-se-1",
        )
        self.assertEqual(
            (await pub_guard.execute(req_pub_se, executor=ok_exec)).error,
            "public_channel_forbidden",
        )

        # 2) 私聊会话伪造 actor_user_id（与 session_id 归属用户不一致）-> target_session_mismatch
        dm_guard = ExecutionGuard(
            outbound_intents=_SimpleIntentRepo(),
            allowed_private_users={"qq:user:20001", "qq:user:99999"},
        )
        for dm_sid in ("qq:dm:20001", "qq:private:20001"):
            spoofed_scope = SessionScope(
                platform="qq",
                session_id=dm_sid,
                target_id="20001",
                is_private=True,
                is_public_channel=False,
            )
            req_spoofed = dm_guard.build_request(
                tool_name="search_memory",
                args={"query": "秘密"},
                scope=spoofed_scope,
                channel_profile=_qq_private_profile(),
                actor_user_id="qq:user:99999",
            )
            self.assertEqual(
                (await dm_guard.execute(req_spoofed, executor=ok_exec)).error,
                "target_session_mismatch",
            )

        # 3) 目标字段多重 @ / 控制字符 / 与 target_user_ids 不一致复检拦截
        target_guard = ExecutionGuard(outbound_intents=_SimpleIntentRepo(), cooldown_seconds=0.0)
        for bad_target, targets in (
            ("@@qq:user:88888", ()),
            ("123\x0045", ()),
            ("qq:user:40002", ("qq:user:30001",)),
        ):
            req_t = target_guard.build_request(
                tool_name="trigger_action_sticker",
                args={"action_name": "攻击", "target_qq": bad_target},
                scope=_qq_group_scope(),
                channel_profile=_qq_group_profile(),
                actor_user_id="qq:user:20001",
                target_user_ids=targets,
            )
            self.assertEqual(
                (
                    await target_guard.execute(
                        req_t,
                        executor=ok_exec,
                        self_id="qq:user:88888",
                    )
                ).error,
                "target_forbidden",
            )
        self.assertEqual(called, 0)

        # 4) 并发副作用冷却竞态：两个并发请求在 executor await 之前即被原子锁串行预占，仅 1 个放行
        concurrent_repo = _SimpleIntentRepo()
        race_guard = ExecutionGuard(
            outbound_intents=concurrent_repo,
            max_calls_per_turn=5,
            cooldown_seconds=10.0,
            clock=lambda: 500.0,
        )
        race_exec_calls = 0

        async def slow_exec(name: str, args: dict[str, Any]) -> dict[str, Any]:
            nonlocal race_exec_calls
            del name, args
            race_exec_calls += 1
            await asyncio.sleep(0.05)
            return {"ok": True}

        req_race_1 = race_guard.build_request(
            tool_name="feed_bot",
            args={"food_name": "小鱼干"},
            scope=_qq_group_scope(),
            channel_profile=_qq_group_profile(),
            actor_user_id="qq:user:20001",
            idempotency_key="race-1",
        )
        req_race_2 = race_guard.build_request(
            tool_name="feed_bot",
            args={"food_name": "奶茶"},
            scope=_qq_group_scope(),
            channel_profile=_qq_group_profile(),
            actor_user_id="qq:user:20001",
            idempotency_key="race-2",
        )
        r1, r2 = await asyncio.gather(
            race_guard.execute(req_race_1, executor=slow_exec, turn_id="race-t1"),
            race_guard.execute(req_race_2, executor=slow_exec, turn_id="race-t2"),
        )
        results = [r1, r2]
        self.assertEqual(sum(1 for r in results if r.ok), 1)
        self.assertEqual([r.error for r in results if not r.ok], ["cooldown_active"])
        self.assertEqual(race_exec_calls, 1)


if __name__ == "__main__":
    unittest.main()
