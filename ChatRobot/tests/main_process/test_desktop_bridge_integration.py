"""Phase 1B 桌面陪伴回环桥接端到端离线集成测试（真实临时 SQLite + 真实回环 HTTP/WS + 桩 LLM）。

覆盖范围：
1. 鉴权与边界防线：未鉴权 401、错误 Bearer 401、URL query `?token=...` 强拒（含携带合法 Header 仍 401）、
   非回环地址 fail-fast 拒启、超 64 KiB Body 返回 413、畸形 JSON 与非法参数返回 400；
2. 发现文件原子生命周期：启动写入 `desktop_bridge.json`（含 `protocol_version=1`, `boot_id`, `pid`,
   `host`, `port`, `token`, `started_at`），退出时仅当 `boot_id` 匹配才清理，幂等双关无异常；
3. 主人私聊完整链路（`ENABLE_DESKTOP_BRIDGE=true`）：`is_owner_dm("desktop:dm:owner")` 为 True、
   `POST /api/v1/chat/send` 经 `BotBrain.handle_incoming()` 触发 8 维情绪味道、`fixed_system_prefix`
   SHA-256 跨轮字节不变、`SendStatus.SENT` 落盘 `messages`、共享规范主人 `owner_memories`（零
   `identity_links` 推断）；`ENABLE_DESKTOP_BRIDGE=false` 不注册 `desktop:user:owner` 且拒收私聊；
4. WebSocket `/api/v1/events` 4 条硬契约：单调 `(boot_id, event_seq)`、PING/PONG、慢客户端超
   `maxlen=64` 队列主动断开且不阻塞健康客户端、单帧超 `64 KiB` 自动降级轻量失效事件、
   客户端异常断连不影响主进程继续服务、停机推送 `shutdown`；
5. 投喂与物理抚摸：`POST /api/v1/actions/feed` 正常投喂与吃撑拦截；`POST /api/v1/events/touch`
   有效区域/手势、服务端冷却门禁、零 LLM 调用与窄字段落盘；
6. 活体记忆审批流：`GET /api/v1/memory/pending` 只读零写盘、`POST /api/v1/memory/approve` 单轨晋升
   `deep_memories` 及幂等重放、`POST /api/v1/memory/reject` 落 `memory_tombstones` 防复活；
7. Doctor 摘要与全端点脱敏：`GET /api/v1/doctor/summary` 短 TTL 缓存与零写盘，校验所有端点与错误响应
   零 Bearer Token / API Key / 宿主绝对路径泄露。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
from websockets.asyncio.client import connect as ws_connect
from websockets.exceptions import InvalidStatus

import tests  # noqa: F401
from adapters.desktop.adapter import DesktopAdapter
from adapters.desktop.bridge_server import DesktopBridgeHandlers, DesktopBridgeServer
from adapters.desktop.dto import (
    DESKTOP_MAX_WS_PAYLOAD_BYTES,
    DESKTOP_PROTOCOL_VERSION,
    DESKTOP_WS_CLIENT_QUEUE_MAXLEN,
    DesktopDoctorSummary,
    DesktopFeedResult,
    DesktopStateSnapshot,
)
from adapters.desktop.factory import build_desktop_adapter
from core.brain import BotBrain
from core.config import Settings
from core.config_values import DesktopBridgeConfig
from core.identifiers import (
    DESKTOP_OWNER_SESSION_ID,
    DESKTOP_OWNER_USER_ID,
    is_owner_dm,
)
from core.llm_providers.protocol import (
    EmbeddingResponse,
    LLMRequest,
    LLMResponse,
    ProviderCapabilities,
)
from core.llm_providers.router import ProviderRouter
from core.memory.living_memory_store import (
    CandidateConflictStatus,
    CandidateSourceKind,
    make_candidate_meta,
)
from core.pipeline.turn_trace import TURN_TRACE_WS_SUMMARY_KEYS
from core.protocol import DesktopBridgePorts, SendStatus
from tests.support import (
    FIXTURE_INSTANCE_ID,
    FIXTURE_PERSONAS_DIR,
    clear_readonly_tree,
    close_brain_databases,
    seal_fixture_instance,
)

_FAKE_GEMINI_SECRET = "AIzaSyDesktopBridgeTestSecretKey1234567890"
_TEST_OWNER_QQ = "10001"


class _RecordingStubProvider:
    """100% 离线确定性桩 Provider，记录调用次数与收到的完整请求。"""

    name: str = "stub"
    capabilities: ProviderCapabilities = ProviderCapabilities(
        supports_chat=True,
        supports_web_search=False,
        supports_vision=False,
        supports_structured_schema=True,
        supports_tools=False,
        supports_embeddings=False,
        supports_thinking=True,
        supports_prefix_cache=True,
    )

    def __init__(self, reply_text: str = "主人好呀，今天也一起加油喵~") -> None:
        self.reply_text = reply_text
        self.calls: list[LLMRequest] = []

    def resolve_model(self, slot: Any, *, explicit_model: str = "") -> str:
        del slot
        return explicit_model or "stub-model"

    async def generate(self, request: LLMRequest) -> LLMResponse:
        self.calls.append(request)
        return LLMResponse(
            text=self.reply_text,
            provider=self.name,
            model="stub-model",
            usage={
                "prompt_tokens": 32,
                "candidates_tokens": 16,
                "total_tokens": 48,
            },
        )

    async def embed(self, texts: Any, *, model: str = "") -> EmbeddingResponse:
        del texts, model
        return EmbeddingResponse(vectors=(), provider=self.name, model="stub-embed")

    async def aclose(self) -> None:
        return None


def _build_temp_settings(
    root: Path,
    *,
    enable_desktop_bridge: bool = True,
    touch_cooldown_seconds: int = 20,
    state_push_min_interval_seconds: float = 0.2,
) -> Settings:
    instances_dir = root / "instances"
    runtime_dir = root / "runtime"
    logs_dir = root / "logs"
    runtime_dir.mkdir(parents=True, exist_ok=True)
    logs_dir.mkdir(parents=True, exist_ok=True)
    seal_fixture_instance(instances_dir, FIXTURE_INSTANCE_ID)

    env_path = root / ".env"
    env_lines = [
        f"GEMINI_API_KEY={_FAKE_GEMINI_SECRET}",
        f"OWNER_QQ={_TEST_OWNER_QQ}",
        f"ALLOWED_PRIVATE_USERS={_TEST_OWNER_QQ}",
        "ALLOWED_GROUPS=20001",
        f"ACTIVE_INSTANCE_ID={FIXTURE_INSTANCE_ID}",
        "PROMPT_PROFILE=full",
        "ENABLE_SATIETY=true",
        "ENABLE_AFFECT_FLAVORS=true",
        "ENABLE_OWNER_MEMORY=true",
        "ENABLE_CROSS_PLATFORM_IDENTITY_LINKS=false",
        "ENABLE_LOCAL_PERCEPTION=false",
        "ENABLE_AUTO_WEB_SEARCH=false",
        "ENABLE_AI_ACTION_TOOLS=false",
        "STICKER_REPLY_PROBABILITY=0.0",
        "MESSAGE_DEBOUNCE_SECONDS=0.0",
        "REPLY_DELAY_SECONDS=0.0",
        "FOLLOWUP_DELAY_SECONDS=0.0",
        "SPLIT_REPLY_BUBBLES=false",
        f"ENABLE_DESKTOP_BRIDGE={'true' if enable_desktop_bridge else 'false'}",
        "DESKTOP_BRIDGE_HOST=127.0.0.1",
        "DESKTOP_BRIDGE_PORT=0",
        f"DESKTOP_TOUCH_COOLDOWN_SECONDS={touch_cooldown_seconds}",
        f"DESKTOP_STATE_PUSH_MIN_INTERVAL_SECONDS={state_push_min_interval_seconds}",
    ]
    env_path.write_text("\n".join(env_lines) + "\n", encoding="utf-8")

    cfg = Settings(
        env_path=env_path,
        personas_dir=FIXTURE_PERSONAS_DIR,
        instances_dir=instances_dir,
        runtime_dir=runtime_dir,
        logs_dir=logs_dir,
    )
    return cfg


def _make_brain_and_adapter(
    root: Path,
    *,
    enable_desktop_bridge: bool = True,
    reply_text: str = "主人好呀，今天也一起加油喵~",
    touch_cooldown_seconds: int = 20,
    doctor_cache_ttl_seconds: float = 30.0,
) -> tuple[BotBrain, DesktopAdapter, _RecordingStubProvider]:
    cfg = _build_temp_settings(
        root,
        enable_desktop_bridge=enable_desktop_bridge,
        touch_cooldown_seconds=touch_cooldown_seconds,
    )
    brain = BotBrain(cfg)
    # 消除测试对宿主机本地挂钟休眠时段 [1, 8) 的时间依赖，确保跨时区 24 小时稳定可复现
    brain.state_engine.knobs = replace(brain.state_engine.knobs, sleep_hours=(0, 0))
    stub = _RecordingStubProvider(reply_text=reply_text)
    brain.llm.router = ProviderRouter(primary=stub)
    adapter = build_desktop_adapter(
        brain,
        config=cfg.desktop_bridge_config,
        runtime_dir=cfg.runtime_dir,
        doctor_cache_ttl_seconds=doctor_cache_ttl_seconds,
        bot_name=cfg.bot_name,
    )
    return brain, adapter, stub


class TestDesktopBridgeIntegration(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self._brains: list[BotBrain] = []
        self._adapters: list[DesktopAdapter] = []

    async def asyncTearDown(self) -> None:
        for adapter in reversed(self._adapters):
            try:
                await adapter.close()
            except Exception:
                pass
        for brain in reversed(self._brains):
            try:
                await brain.shutdown()
            except Exception:
                close_brain_databases(brain)
        clear_readonly_tree(self.root)
        self._tmp.cleanup()

    def _track(
        self,
        brain: BotBrain,
        adapter: DesktopAdapter,
    ) -> tuple[BotBrain, DesktopAdapter]:
        self._brains.append(brain)
        self._adapters.append(adapter)
        return brain, adapter

    async def test_non_loopback_fail_fast_and_discovery_file_lifecycle(self) -> None:
        # 1. 非回环主机 fail-fast 拒启（配置对象与服务端均拒绝）
        for bad_host in ("0.0.0.0", "192.168.1.50", "example.com", "::"):
            with self.assertRaises(ValueError):
                DesktopBridgeConfig(enable_desktop_bridge=True, host=bad_host, port=0)

            dummy_handlers = DesktopBridgeHandlers(
                get_state_snapshot=lambda b, s: DesktopStateSnapshot(boot_id=b, event_seq=s),
                handle_chat_send=lambda _t: asyncio.sleep(0, result={"ok": True}),
                handle_feed=lambda _f: asyncio.sleep(0, result=DesktopFeedResult(accepted=True)),
                handle_touch=lambda _e: asyncio.sleep(0, result={"accepted": True}),
                handle_list_pending_memories=lambda _l: asyncio.sleep(0, result=()),
                handle_approve_memory=lambda _i: asyncio.sleep(0, result={"ok": True}),
                handle_reject_memory=lambda _i: asyncio.sleep(0, result={"ok": True}),
                handle_doctor_summary=lambda: asyncio.sleep(0, result=DesktopDoctorSummary()),
            )
            with self.assertRaises(ValueError):
                DesktopBridgeServer(
                    host=bad_host,
                    port=0,
                    discovery_path=self.root / "bad.json",
                    handlers=dummy_handlers,
                )

        # 2. 启动后原子写入发现文件，关闭后按 boot_id 清理，且双关幂等
        brain, adapter, _ = _make_brain_and_adapter(self.root)
        self._track(brain, adapter)
        self.assertIsInstance(brain, DesktopBridgePorts)
        self.assertIs(brain.runtime_ctx.adapters.get("desktop"), adapter)

        await adapter.start()
        disc_path = adapter.discovery_path
        self.assertTrue(disc_path.is_file())
        disc = json.loads(disc_path.read_text(encoding="utf-8"))
        self.assertEqual(disc["protocol_version"], DESKTOP_PROTOCOL_VERSION)
        self.assertEqual(disc["boot_id"], adapter.boot_id)
        self.assertEqual(disc["host"], "127.0.0.1")
        self.assertGreater(disc["port"], 0)
        self.assertEqual(disc["port"], adapter.bound_port)
        self.assertEqual(disc["token"], adapter.auth_token)
        self.assertGreater(disc["pid"], 0)
        self.assertGreater(disc["started_at"], 0)

        # 关闭后删除匹配 boot_id 的发现文件，且幂等可重入
        await adapter.close()
        await adapter.close()
        self.assertFalse(disc_path.exists())

    async def test_discovery_file_not_removed_if_boot_id_changed(self) -> None:
        brain, adapter, _ = _make_brain_and_adapter(self.root)
        self._track(brain, adapter)
        await adapter.start()
        disc_path = adapter.discovery_path
        self.assertTrue(disc_path.is_file())

        # 模拟新进程已接管并覆写了不同 boot_id 的发现文件
        disc_path.write_text(
            json.dumps({"protocol_version": 1, "boot_id": "newer-process-boot-id"}),
            encoding="utf-8",
        )
        await adapter.close()
        self.assertTrue(disc_path.is_file())
        self.assertEqual(
            json.loads(disc_path.read_text(encoding="utf-8"))["boot_id"],
            "newer-process-boot-id",
        )

    async def test_strict_auth_and_payload_validation(self) -> None:
        brain, adapter, _ = _make_brain_and_adapter(self.root)
        self._track(brain, adapter)
        await adapter.start()

        base = f"http://127.0.0.1:{adapter.bound_port}"
        valid_headers = {"Authorization": f"Bearer {adapter.auth_token}"}

        async with httpx.AsyncClient(base_url=base, timeout=5.0, trust_env=False) as client:
            # 未鉴权 -> 401
            r = await client.get("/api/v1/health")
            self.assertEqual(r.status_code, 401)
            self.assertNotIn(adapter.auth_token, r.text)

            r = await client.get("/api/v1/state")
            self.assertEqual(r.status_code, 401)

            # 错误 Bearer -> 401
            r = await client.get("/api/v1/health", headers={"Authorization": "Bearer wrong-token"})
            self.assertEqual(r.status_code, 401)

            # URL query 带 token（即使同时携带合法 Bearer Header！）必须强拒 401
            r = await client.get(
                f"/api/v1/health?token={adapter.auth_token}",
                headers=valid_headers,
            )
            self.assertEqual(r.status_code, 401)
            self.assertEqual(r.json()["error"], "query_token_forbidden")
            self.assertNotIn(adapter.auth_token, r.text)

            # 合法 Header 访问 /health -> 200 且零业务数据
            r = await client.get("/api/v1/health", headers=valid_headers)
            self.assertEqual(r.status_code, 200)
            health = r.json()
            self.assertEqual(
                set(health.keys()),
                {"ok", "protocol_version", "boot_id", "event_seq"},
            )
            self.assertTrue(health["ok"])
            self.assertEqual(health["boot_id"], adapter.boot_id)

            # 超 64 KiB JSON Body -> 413
            oversized = json.dumps({"text": "a" * (65 * 1024)}).encode("utf-8")
            r = await client.post("/api/v1/chat/send", content=oversized, headers=valid_headers)
            self.assertEqual(r.status_code, 413)

            # 畸形 JSON -> 400
            r = await client.post("/api/v1/chat/send", content=b"{bad json", headers=valid_headers)
            self.assertEqual(r.status_code, 400)

            # 空文本 / 超 2000 字符 -> 400
            r = await client.post("/api/v1/chat/send", json={"text": "   "}, headers=valid_headers)
            self.assertEqual(r.status_code, 400)
            r = await client.post(
                "/api/v1/chat/send",
                json={"text": "测" * 2001},
                headers=valid_headers,
            )
            self.assertEqual(r.status_code, 400)

            # 非法 candidate_id（bool / str / 0 / float）-> 400
            for bad_cid in (True, False, "1", 0, -5, 1.5, None):
                r = await client.post(
                    "/api/v1/memory/approve",
                    json={"candidate_id": bad_cid},
                    headers=valid_headers,
                )
                self.assertEqual(r.status_code, 400, f"expected 400 for {bad_cid!r}")

            # 非法 touch zone/gesture -> 400
            r = await client.post(
                "/api/v1/events/touch",
                json={"zone": "tail", "gesture": "tap"},
                headers=valid_headers,
            )
            self.assertEqual(r.status_code, 400)

        # WS 无 Header 与 URL query 带 token 均在握手前被 401 拒绝
        ws_url = f"ws://127.0.0.1:{adapter.bound_port}/api/v1/events"
        with self.assertRaises(InvalidStatus) as ctx_no_auth:
            async with ws_connect(ws_url, proxy=None):
                pass
        self.assertEqual(ctx_no_auth.exception.response.status_code, 401)

        with self.assertRaises(InvalidStatus) as ctx_query_tok:
            async with ws_connect(
                f"{ws_url}?token={adapter.auth_token}",
                additional_headers=valid_headers,
                proxy=None,
            ):
                pass
        self.assertEqual(ctx_query_tok.exception.response.status_code, 401)

    async def test_owner_dm_chat_e2e_affect_prefix_hash_and_memory_sharing(self) -> None:
        brain, adapter, stub = _make_brain_and_adapter(
            self.root,
            enable_desktop_bridge=True,
            reply_text="哼哼，被主人夸得尾巴都翘起来啦喵~",
        )
        self._track(brain, adapter)
        await adapter.start()

        # 验证桌面主人身份闭合
        self.assertTrue(is_owner_dm(DESKTOP_OWNER_SESSION_ID, brain.cfg.owner_users))
        self.assertEqual(brain.canonical_owner_user_id, f"qq:user:{_TEST_OWNER_QQ}")
        self.assertFalse(brain.cfg.enable_cross_platform_identity_links)

        # 预置一条归属于规范主主人 qq:user:10001 的私密主人记忆，校验桌面私聊可合法共享
        brain.memory.upsert_owner_memory(
            owner_id=f"qq:user:{_TEST_OWNER_QQ}",
            category="偏好",
            content="主人最喜欢喝热抹茶拿铁",
            share_in_group=False,
        )

        prefix_sha_before = hashlib.sha256(brain.fixed_system_prefix.encode("utf-8")).hexdigest()
        base = f"http://127.0.0.1:{adapter.bound_port}"
        headers = {"Authorization": f"Bearer {adapter.auth_token}"}
        ws_url = f"ws://127.0.0.1:{adapter.bound_port}/api/v1/events"

        async with (
            ws_connect(ws_url, additional_headers=headers, proxy=None) as ws,
            httpx.AsyncClient(base_url=base, timeout=10.0, trust_env=False) as client,
        ):
            r = await client.post(
                "/api/v1/chat/send",
                json={"text": "你今天真棒最喜欢你啦！"},
                headers=headers,
            )
            self.assertEqual(r.status_code, 200)
            body = r.json()
            self.assertTrue(body["ok"])
            self.assertEqual(body["send_status"], "sent")
            self.assertIn("尾巴都翘起来", body["reply_text"])
            self.assertTrue(any(mid.startswith("desktop:msg:") for mid in body["message_ids"]))

            # 读取 WS 推送事件并校验单调递增 (boot_id, event_seq)
            received: list[dict[str, Any]] = []
            while True:
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=0.6)
                except TimeoutError:
                    break
                received.append(json.loads(raw))
                if any(ev["type"] == "state_updated" for ev in received):
                    # 稍等一次确保没有紧随事件
                    continue

            self.assertTrue(received)
            seqs = [ev["event_seq"] for ev in received]
            self.assertEqual(seqs, sorted(seqs))
            self.assertEqual(len(seqs), len(set(seqs)))
            self.assertTrue(all(ev["boot_id"] == adapter.boot_id for ev in received))
            event_types = {ev["type"] for ev in received}
            self.assertIn("chat_bubble", event_types)
            self.assertIn("chat_reply", event_types)
            self.assertIn("state_updated", event_types)

            # 校验固定前缀零漂移
            prefix_sha_after = hashlib.sha256(brain.fixed_system_prefix.encode("utf-8")).hexdigest()
            self.assertEqual(prefix_sha_before, prefix_sha_after)

            # 校验 LLM 收到固定前缀且动态上下文共享了规范主主人的私密记忆
            self.assertEqual(len(stub.calls), 1)
            llm_req = stub.calls[0]
            self.assertEqual(llm_req.system_instruction, brain.fixed_system_prefix)
            prompt_joined = "\n".join(
                part.text
                for msg in llm_req.messages
                for part in msg.parts
                if getattr(part, "text", None)
            )
            self.assertIn("热抹茶拿铁", prompt_joined)

            # 校验 SendStatus.SENT 后的消息已持久化至真实 SQLite
            saved_msgs = brain.memory.get_recent_messages(DESKTOP_OWNER_SESSION_ID, limit=10)
            roles = [m.role for m in saved_msgs]
            self.assertIn("user", roles)
            self.assertIn("assistant", roles)

            # 校验 8 维情绪味道已触发并透出到 GET /api/v1/state
            state_resp = await client.get("/api/v1/state", headers=headers)
            self.assertEqual(state_resp.status_code, 200)
            state_json = state_resp.json()
            self.assertEqual(state_json["protocol_version"], DESKTOP_PROTOCOL_VERSION)
            self.assertEqual(state_json["boot_id"], adapter.boot_id)
            self.assertTrue(state_json["affect"]["has_active"])
            self.assertGreater(len(state_json["affect"]["active_items"]), 0)

    async def test_disabled_bridge_does_not_register_desktop_owner(self) -> None:
        sub_root = self.root / "disabled_case"
        sub_root.mkdir()
        brain, adapter, stub = _make_brain_and_adapter(
            sub_root,
            enable_desktop_bridge=False,
        )
        self._track(brain, adapter)
        self.assertNotIn(DESKTOP_OWNER_USER_ID, brain.cfg.owner_users)
        self.assertNotIn(DESKTOP_OWNER_USER_ID, brain.cfg.allowed_private_users)
        self.assertNotIn(DESKTOP_OWNER_USER_ID, brain.cfg.admin_users)
        self.assertFalse(is_owner_dm(DESKTOP_OWNER_SESSION_ID, brain.cfg.owner_users))

        await adapter.start()
        base = f"http://127.0.0.1:{adapter.bound_port}"
        headers = {"Authorization": f"Bearer {adapter.auth_token}"}
        async with httpx.AsyncClient(base_url=base, timeout=5.0, trust_env=False) as client:
            r = await client.post("/api/v1/chat/send", json={"text": "你好"}, headers=headers)
            self.assertEqual(r.status_code, 200)
            body = r.json()
            self.assertFalse(body["ok"])
            self.assertEqual(body["send_status"], "skipped")
            self.assertEqual(len(stub.calls), 0)

    async def test_ws_slow_client_eviction_oversize_downgrade_and_resilience(self) -> None:
        brain, adapter, _ = _make_brain_and_adapter(self.root)
        self._track(brain, adapter)
        await adapter.start()

        headers = {"Authorization": f"Bearer {adapter.auth_token}"}
        ws_url = f"ws://127.0.0.1:{adapter.bound_port}/api/v1/events"

        async with (
            ws_connect(
                ws_url, additional_headers=headers, proxy=None, close_timeout=1.0
            ) as healthy_ws,
            ws_connect(
                ws_url, additional_headers=headers, proxy=None, close_timeout=1.0
            ) as slow_ws,
        ):
            # 等服务端登记两个客户端
            for _ in range(20):
                if adapter.bridge_server.ws_client_count == 2:
                    break
                await asyncio.sleep(0.02)
            self.assertEqual(adapter.bridge_server.ws_client_count, 2)

            # 1. PING/PONG 正常
            pong_waiter = await healthy_ws.ping(b"ping-check")
            await asyncio.wait_for(pong_waiter, timeout=2.0)

            # 2. 单帧超过 64 KiB -> 自动降级为轻量失效事件，且严格单调
            huge_payload = {
                "blob": {f"k{i}": ("x" * 1500) for i in range(60)},
            }
            seq_huge = adapter.bridge_server.broadcast_event("background_activity", huge_payload)
            raw_huge = await asyncio.wait_for(healthy_ws.recv(), timeout=2.0)
            self.assertLessEqual(len(raw_huge.encode("utf-8")), DESKTOP_MAX_WS_PAYLOAD_BYTES)
            ev_huge = json.loads(raw_huge)
            self.assertEqual(ev_huge["event_seq"], seq_huge)
            self.assertEqual(ev_huge["type"], "state_updated")
            self.assertTrue(ev_huge["payload"]["invalidated"])
            self.assertEqual(ev_huge["payload"]["reason"], "payload_too_large")

            # 先消费 slow_ws 上该条消息，然后冻结其中某个内部慢客户端（模拟不消费积压）
            await asyncio.wait_for(slow_ws.recv(), timeout=2.0)

            # 暂停 slow_ws 对应的服务端 writer_task（模拟 TCP 写缓冲阻塞），使队列满 64 条触发淘汰
            clients = list(adapter.bridge_server._ws_clients.values())
            self.assertEqual(len(clients), 2)
            # 构造一个真实的慢速客户端队列阻塞场景：通过同步突发送 > 64 条，
            # 先给 slow_client 预占满 64 槽位（healthy_client 队列保持空）
            # 先精准识别哪一个是 healthy_ws：发 1 条探测帧仅由 healthy_ws 消费
            healthy_probe_seq = adapter.bridge_server.broadcast_event(
                "background_activity", {"activity": "probe"}
            )
            ev_probe = json.loads(await asyncio.wait_for(healthy_ws.recv(), timeout=2.0))
            self.assertEqual(ev_probe["event_seq"], healthy_probe_seq)
            await asyncio.wait_for(slow_ws.recv(), timeout=2.0)

            # 通过模拟单个客户端 protocol_lock 被慢网络占用，确保满队 64 立即断开该慢客户端且不阻塞健康客户端
            slow_client = clients[1]
            # 锁定 slow_client 的 protocol_lock 模拟对端 TCP 窗口满阻塞
            await slow_client.protocol_lock.acquire()
            try:
                for idx in range(DESKTOP_WS_CLIENT_QUEUE_MAXLEN + 5):
                    adapter.bridge_server.broadcast_event(
                        "background_activity", {"activity": f"burst_{idx}"}
                    )
                    # 给健康客户端 writer 机会排空队列，而 slow_client 被 protocol_lock 阻塞会立刻满队被踢
                    await asyncio.sleep(0)
            finally:
                if slow_client.protocol_lock.locked():
                    slow_client.protocol_lock.release()

            # 慢客户端应被立即踢出（<= 1 个存活连接）
            self.assertEqual(adapter.bridge_server.ws_client_count, 1)
            self.assertTrue(slow_client.dropped)

            # 校验健康客户端在慢客户端被踢后仍持续正常接收新事件（零阻塞）
            after_evict_seq = adapter.bridge_server.broadcast_event(
                "background_activity", {"activity": "post_evict_ok"}
            )
            seen_post_evict = False
            for _ in range(DESKTOP_WS_CLIENT_QUEUE_MAXLEN + 10):
                ev = json.loads(await asyncio.wait_for(healthy_ws.recv(), timeout=2.0))
                if ev["event_seq"] == after_evict_seq:
                    self.assertEqual(ev["payload"]["activity"], "post_evict_ok")
                    seen_post_evict = True
                    break
            self.assertTrue(seen_post_evict)

            # 校验 state_push_min_interval_seconds 节流语义
            adapter.bridge_server.update_state_push_min_interval(5.0)
            first_seq = adapter.bridge_server.broadcast_state_updated(
                {"activity_mode": "活跃"}, force=False
            )
            second_seq = adapter.bridge_server.broadcast_state_updated(
                {"activity_mode": "活跃"}, force=False
            )
            self.assertIsNotNone(first_seq)
            self.assertIsNone(second_seq)
            forced_seq = adapter.bridge_server.broadcast_state_updated(
                {"activity_mode": "活跃"}, force=True
            )
            self.assertIsNotNone(forced_seq)

        # 3. 全部 WS 断开后，主进程与 HTTP 服务完全不受影响，继续正常响应
        await asyncio.sleep(0.05)
        self.assertEqual(adapter.bridge_server.ws_client_count, 0)
        base = f"http://127.0.0.1:{adapter.bound_port}"
        async with httpx.AsyncClient(base_url=base, timeout=5.0, trust_env=False) as client:
            r = await client.get("/api/v1/health", headers=headers)
            self.assertEqual(r.status_code, 200)
            self.assertTrue(r.json()["ok"])

        # 4. 重连后停机收到 shutdown 事件
        async with ws_connect(
            ws_url, additional_headers=headers, proxy=None, close_timeout=1.0
        ) as shutdown_ws:
            for _ in range(20):
                if adapter.bridge_server.ws_client_count == 1:
                    break
                await asyncio.sleep(0.02)
            close_task = asyncio.create_task(adapter.close())
            raw_sd = await asyncio.wait_for(shutdown_ws.recv(), timeout=2.0)
            ev_sd = json.loads(raw_sd)
            self.assertEqual(ev_sd["type"], "shutdown")
            await close_task

    async def test_feed_action_and_touch_cooldown_zero_llm(self) -> None:
        brain, adapter, stub = _make_brain_and_adapter(
            self.root,
            touch_cooldown_seconds=30,
        )
        self._track(brain, adapter)
        await adapter.start()

        # 初始化饱食度为 60
        st = brain.state_engine.get_state()
        st.satiety = 60.0
        st.satiety_updated_at = int(time.time())
        brain.state_engine.save_state(st)

        base = f"http://127.0.0.1:{adapter.bound_port}"
        headers = {"Authorization": f"Bearer {adapter.auth_token}"}

        async with httpx.AsyncClient(base_url=base, timeout=5.0, trust_env=False) as client:
            # 1. 正常投喂火锅 -> accepted=True, action_hint=eat_hotpot
            r = await client.post(
                "/api/v1/actions/feed",
                json={"food_name": "牛肉火锅"},
                headers=headers,
            )
            self.assertEqual(r.status_code, 200)
            feed_ok = r.json()
            self.assertTrue(feed_ok["accepted"])
            self.assertEqual(feed_ok["action_hint"], "eat_hotpot")
            self.assertGreater(feed_ok["satiety_after"], feed_ok["satiety_before"])

            # 2. 吃撑（>= 95）拦截
            st2 = brain.state_engine.get_state()
            st2.satiety = 98.0
            st2.satiety_updated_at = int(time.time())
            brain.state_engine.save_state(st2)

            r = await client.post(
                "/api/v1/actions/feed",
                json={"food_name": "小鱼干"},
                headers=headers,
            )
            self.assertEqual(r.status_code, 200)
            feed_stuffed = r.json()
            self.assertFalse(feed_stuffed["accepted"])
            self.assertEqual(feed_stuffed["rejected_reason"], "stuffed")

            # 3. 物理抚摸：首次成功 + 零 LLM 调用 + 窄字段不覆写水位 updated_at
            before_st = brain.state_engine.get_state()
            r = await client.post(
                "/api/v1/events/touch",
                json={"zone": "head", "gesture": "stroke"},
                headers=headers,
            )
            self.assertEqual(r.status_code, 200)
            touch1 = r.json()
            self.assertTrue(touch1["accepted"])
            self.assertTrue(touch1["affect_updated"])
            self.assertEqual(touch1["pose_hint"], "play_pet_cat")
            self.assertEqual(len(stub.calls), 0)

            after_st = brain.state_engine.get_state()
            self.assertEqual(after_st.updated_at, before_st.updated_at)
            self.assertEqual(after_st.satiety, before_st.satiety)
            self.assertTrue(brain.state_engine.get_affect_flavors().active)

            # 4. 冷却期内第二次抚摸 -> accepted=False, reason=cooldown, 零 LLM 调用
            r = await client.post(
                "/api/v1/events/touch",
                json={"zone": "cheek", "gesture": "tap", "client_ts": 9999999999},
                headers=headers,
            )
            self.assertEqual(r.status_code, 200)
            touch2 = r.json()
            self.assertFalse(touch2["accepted"])
            self.assertEqual(touch2["reason"], "cooldown")
            self.assertGreater(touch2["cooldown_remaining_seconds"], 0)
            self.assertEqual(len(stub.calls), 0)

    async def test_memory_approval_promote_reject_tombstone_and_sanitization(self) -> None:
        brain, adapter, _ = _make_brain_and_adapter(
            self.root,
            doctor_cache_ttl_seconds=60.0,
        )
        self._track(brain, adapter)
        await adapter.start()

        now_ts = int(time.time())
        living = brain.memory.living
        # 插入两条待审批候选（含敏感路径测试串，校验外发脱敏）
        cid_approve = living.upsert_memory_candidate(
            DESKTOP_OWNER_SESSION_ID,
            f"主人周末喜欢去咖啡馆看书（路径 {self.root / 'secret.db'}）",
            subject_user_id=DESKTOP_OWNER_USER_ID,
            category="偏好",
            confidence=0.88,
            now_ts=now_ts,
        )
        cid_reject = living.upsert_memory_candidate(
            DESKTOP_OWNER_SESSION_ID,
            "错误的习惯猜测应当被永久墓碑拦截",
            subject_user_id=DESKTOP_OWNER_USER_ID,
            category="偏好",
            confidence=0.55,
            now_ts=now_ts,
        )
        assert cid_approve is not None and cid_reject is not None
        living.save_candidate_meta(
            cid_approve,
            make_candidate_meta(
                CandidateSourceKind.USER_EXPLICIT.value,
                conflict_status=CandidateConflictStatus.NONE.value,
            ),
            now_ts=now_ts,
        )
        living.save_candidate_meta(
            cid_reject,
            make_candidate_meta(
                CandidateSourceKind.INFERRED.value,
                conflict_status=CandidateConflictStatus.POTENTIAL_CONFLICT.value,
            ),
            now_ts=now_ts,
        )
        with brain.memory.db.lock, brain.memory.db.conn:
            brain.memory.db.conn.execute(
                "UPDATE memory_candidates SET status = 'needs_approval' WHERE id IN (?, ?)",
                (cid_approve, cid_reject),
            )

        base = f"http://127.0.0.1:{adapter.bound_port}"
        headers = {"Authorization": f"Bearer {adapter.auth_token}"}
        ws_url = f"ws://127.0.0.1:{adapter.bound_port}/api/v1/events"

        async with (
            ws_connect(ws_url, additional_headers=headers, proxy=None) as ws,
            httpx.AsyncClient(base_url=base, timeout=5.0, trust_env=False) as client,
        ):
            # 1. GET /api/v1/memory/pending 严格只读（0 SQLite 写入）且脱敏宿主路径
            writes: list[str] = []

            def _trace(sql: str) -> None:
                upper = sql.strip().upper()
                if upper.startswith(("INSERT", "UPDATE", "DELETE", "REPLACE")):
                    writes.append(sql)

            brain.memory.db.conn.set_trace_callback(_trace)
            try:
                r = await client.get("/api/v1/memory/pending", headers=headers)
            finally:
                brain.memory.db.conn.set_trace_callback(None)

            self.assertEqual(r.status_code, 200)
            self.assertEqual(writes, [])
            pending_data = r.json()
            self.assertEqual(pending_data["count"], 2)
            self.assertNotIn(str(self.root), r.text)
            self.assertIn("[PATH_REDACTED]", r.text)

            # 2. POST /api/v1/memory/approve -> 晋升 deep_memories + 幂等
            r = await client.post(
                "/api/v1/memory/approve",
                json={"candidate_id": cid_approve},
                headers=headers,
            )
            self.assertEqual(r.status_code, 200)
            app_res = r.json()
            self.assertTrue(app_res["ok"])
            self.assertEqual(app_res["result"], "approved")
            self.assertGreater(app_res["deep_memory_id"], 0)

            deep_list = living.get_active_deep_memories(DESKTOP_OWNER_SESSION_ID, now_ts=now_ts)
            self.assertTrue(any(d.id == app_res["deep_memory_id"] for d in deep_list))

            # 重复审批幂等
            r_dup = await client.post(
                "/api/v1/memory/approve",
                json={"candidate_id": cid_approve},
                headers=headers,
            )
            self.assertEqual(r_dup.status_code, 200)
            self.assertFalse(r_dup.json()["ok"])
            self.assertEqual(r_dup.json()["result"], "already_promoted")

            # 3. POST /api/v1/memory/reject -> 写 memory_tombstones 防复活
            r = await client.post(
                "/api/v1/memory/reject",
                json={"candidate_id": cid_reject},
                headers=headers,
            )
            self.assertEqual(r.status_code, 200)
            rej_res = r.json()
            self.assertTrue(rej_res["ok"])
            self.assertEqual(rej_res["result"], "rejected")
            self.assertTrue(rej_res["tombstone_written"])

            # 校验防复活：相同内容再次 upsert 必须被墓碑阻断返回 None
            resurrected = living.upsert_memory_candidate(
                DESKTOP_OWNER_SESSION_ID,
                "错误的习惯猜测应当被永久墓碑拦截",
                subject_user_id=DESKTOP_OWNER_USER_ID,
                category="偏好",
                confidence=0.95,
                now_ts=now_ts + 10,
            )
            self.assertIsNone(resurrected)

            # 校验 WS 收到 pending_memory_changed 与 state_updated
            seen_types: set[str] = set()
            while True:
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=0.3)
                except TimeoutError:
                    break
                seen_types.add(json.loads(raw)["type"])
            self.assertIn("pending_memory_changed", seen_types)
            self.assertIn("state_updated", seen_types)

            # 4. GET /api/v1/doctor/summary 只读 + 短 TTL 缓存 + 全端点零敏感泄露
            r_doc1 = await client.get("/api/v1/doctor/summary", headers=headers)
            self.assertEqual(r_doc1.status_code, 200)
            doc1 = r_doc1.json()
            self.assertEqual(doc1["schema_version"], 1)
            self.assertEqual(doc1["mode"], "offline")
            self.assertEqual(doc1["exit_code"], 0)
            self.assertGreaterEqual(len(doc1["checks"]), 6)

            r_doc2 = await client.get("/api/v1/doctor/summary", headers=headers)
            self.assertEqual(r_doc2.status_code, 200)
            self.assertEqual(r_doc2.json()["checked_at"], doc1["checked_at"])

            r_state = await client.get("/api/v1/state", headers=headers)
            self.assertEqual(r_state.status_code, 200)

            # 全响应零敏感泄露断言（Bearer Token / GEMINI_API_KEY / 宿主绝对路径）
            forbidden_needles = (
                adapter.auth_token,
                _FAKE_GEMINI_SECRET,
                str(self.root),
                str(brain.instance_dir),
            )
            for label, text_body in (
                ("doctor", r_doc1.text),
                ("state", r_state.text),
                ("pending", r.text),
            ):
                for needle in forbidden_needles:
                    self.assertNotIn(
                        needle,
                        text_body,
                        f"sensitive value leaked in {label} response",
                    )

    async def test_p1_regressions_huge_digits_send_lifecycle_zero_levels_and_sleep_touch(
        self,
    ) -> None:
        brain, adapter, stub = _make_brain_and_adapter(
            self.root,
            touch_cooldown_seconds=30,
        )
        self._track(brain, adapter)

        # 1. 启动前 send_text_with_outcome / send_image_with_outcome 必须返回 FAILED
        pre_text = await adapter.send_text_with_outcome(
            target_id="owner",
            text="未启动前不应视为已发送",
            is_private=True,
        )
        self.assertIs(pre_text.status, SendStatus.FAILED)
        self.assertEqual(pre_text.reason, "desktop_bridge_not_running")
        pre_img = await adapter.send_image_with_outcome(
            target_id="owner",
            image_path=self.root / "fake.png",
            is_private=True,
        )
        self.assertIs(pre_img.status, SendStatus.FAILED)
        self.assertEqual(pre_img.reason, "desktop_bridge_not_running")

        await adapter.start()
        base = f"http://127.0.0.1:{adapter.bound_port}"
        headers = {"Authorization": f"Bearer {adapter.auth_token}"}

        async with httpx.AsyncClient(base_url=base, timeout=5.0, trust_env=False) as client:
            # 2. 超大数字串 limit 与 Content-Length 均返回 400（绝不触发 int() 500）
            huge_digits = "9" * 5000
            r_lim = await client.get(f"/api/v1/memory/pending?limit={huge_digits}", headers=headers)
            self.assertEqual(r_lim.status_code, 400)
            self.assertEqual(r_lim.json()["error"], "invalid_limit")

            reader, writer = await asyncio.open_connection("127.0.0.1", adapter.bound_port)
            try:
                raw_req = (
                    f"POST /api/v1/chat/send HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{adapter.bound_port}\r\n"
                    f"Authorization: Bearer {adapter.auth_token}\r\n"
                    f"Content-Length: {huge_digits}\r\n"
                    f"\r\n"
                ).encode("ascii")
                writer.write(raw_req)
                await writer.drain()
                raw_resp = await asyncio.wait_for(reader.read(4096), timeout=2.0)
                status_line = raw_resp.split(b"\r\n", 1)[0].decode("ascii")
                self.assertIn("400", status_line)
            finally:
                writer.close()
                await writer.wait_closed()

            # RFC 9110 Connection token 严格校验（伪子串不得视为 upgrade）
            r_fake_ws = await client.get(
                "/api/v1/events",
                headers={
                    **headers,
                    "Upgrade": "websocket",
                    "Connection": "x-not-upgrade-token",
                },
            )
            self.assertEqual(r_fake_ws.status_code, 426)

            # 3. 0.0 精力与 0.0 饱食度在 GET /api/v1/state 中精确保留（不被 falsy or 覆盖为 80/70）
            now_ts = int(time.time())
            st = brain.state_engine.get_state()
            st.energy = 0.0
            st.satiety = 0.0
            st.activity_mode = "犯困"
            st.activity_mode_since = now_ts
            st.updated_at = now_ts
            st.last_active_ts = now_ts
            st.satiety_updated_at = now_ts
            brain.state_engine.save_state(st)

            r_zero = await client.get("/api/v1/state", headers=headers)
            self.assertEqual(r_zero.status_code, 200)
            snap_zero = r_zero.json()
            self.assertEqual(snap_zero["levels"]["energy"], 0.0)
            self.assertEqual(snap_zero["levels"]["satiety"], 0.0)
            self.assertIn(snap_zero["micro_state"]["energy_band"], {"low", "sleeping"})

            # 进一步直接验证 active 模式 + energy=0.0 不会因 falsy `or 80.0` 退化成 high/idle
            with patch.object(
                brain,
                "get_desktop_micro_state_inputs",
                return_value={
                    "activity_mode": "活跃",
                    "energy": 0.0,
                    "satiety": 0.0,
                    "pending_approval_count": 0,
                },
            ):
                r_zero_active = await client.get("/api/v1/state", headers=headers)
                self.assertEqual(r_zero_active.status_code, 200)
                micro_zero = r_zero_active.json()["micro_state"]
                self.assertEqual(micro_zero["energy_band"], "low")
                self.assertEqual(micro_zero["pose_hint"], "act_yawn")

            # 4. 休眠态下 POST /api/v1/events/touch 必须返回 sleeping，不改情绪且不消耗冷却
            st_sleep = brain.state_engine.get_state()
            st_sleep.activity_mode = "休眠"
            st_sleep.activity_mode_since = now_ts
            st_sleep.updated_at = now_ts
            st_sleep.last_active_ts = now_ts
            brain.state_engine.save_state(st_sleep)

            r_sleep_touch = await client.post(
                "/api/v1/events/touch",
                json={"zone": "head", "gesture": "stroke"},
                headers=headers,
            )
            self.assertEqual(r_sleep_touch.status_code, 200)
            sleep_body = r_sleep_touch.json()
            self.assertFalse(sleep_body["accepted"])
            self.assertEqual(sleep_body["reason"], "sleeping")
            self.assertEqual(sleep_body["pose_hint"], "act_nap")
            self.assertFalse(sleep_body["affect_updated"])
            self.assertEqual(len(brain.state_engine.get_affect_flavors().active), 0)
            self.assertEqual(len(stub.calls), 0)

            # 醒来后立即抚摸应成功（证明休眠态拦截未消耗冷却）
            st_awake = brain.state_engine.get_state()
            st_awake.activity_mode = "活跃"
            st_awake.energy = 85.0
            st_awake.activity_mode_since = now_ts
            st_awake.updated_at = now_ts
            st_awake.last_active_ts = now_ts
            brain.state_engine.save_state(st_awake)

            r_awake_touch = await client.post(
                "/api/v1/events/touch",
                json={"zone": "head", "gesture": "stroke"},
                headers=headers,
            )
            self.assertEqual(r_awake_touch.status_code, 200)
            self.assertTrue(r_awake_touch.json()["accepted"])
            self.assertTrue(r_awake_touch.json()["affect_updated"])

            # 5. 已过期候选执行 reject 仅标记 expired、绝不写入墓碑
            expired_cid = brain.memory.living.upsert_memory_candidate(
                DESKTOP_OWNER_SESSION_ID,
                "已过期候选不应被误写入墓碑",
                subject_user_id=DESKTOP_OWNER_USER_ID,
                category="偏好",
                confidence=0.7,
                expires_at=now_ts - 60,
                now_ts=now_ts - 120,
            )
            assert expired_cid is not None
            with brain.memory.db.lock, brain.memory.db.conn:
                brain.memory.db.conn.execute(
                    "UPDATE memory_candidates SET status = 'needs_approval' WHERE id = ?",
                    (expired_cid,),
                )
            r_exp_rej = await client.post(
                "/api/v1/memory/reject",
                json={"candidate_id": expired_cid},
                headers=headers,
            )
            self.assertEqual(r_exp_rej.status_code, 200)
            exp_body = r_exp_rej.json()
            self.assertFalse(exp_body["ok"])
            self.assertEqual(exp_body["result"], "expired")
            self.assertFalse(exp_body["tombstone_written"])
            refreshed_cand = brain.memory.living.get_candidate(expired_cid)
            assert refreshed_cand is not None
            self.assertEqual(refreshed_cand.status, "expired")

        # 6. 关闭后 send_text_with_outcome 必须返回 FAILED
        await adapter.close()
        post_text = await adapter.send_text_with_outcome(
            target_id="owner",
            text="关闭后不应视为已发送",
            is_private=True,
        )
        self.assertIs(post_text.status, SendStatus.FAILED)
        self.assertEqual(post_text.reason, "desktop_bridge_not_running")

    async def test_concurrent_async_outbound_does_not_leak_into_chat_capture(self) -> None:
        """聊天请求挂起期间，其他并发协程调用 send_text_with_outcome 绝不并入本轮聊天回复。"""
        brain, adapter, _ = _make_brain_and_adapter(self.root)
        self._track(brain, adapter)
        await adapter.start()

        entered_chat = asyncio.Event()
        release_chat = asyncio.Event()

        async def _slow_handle_incoming(msg: Any, adp: Any) -> None:
            del msg
            entered_chat.set()
            await release_chat.wait()
            await adp.send_text_with_outcome(
                target_id="owner",
                text="这是本轮聊天专属回复",
                is_private=True,
            )

        base = f"http://127.0.0.1:{adapter.bound_port}"
        headers = {"Authorization": f"Bearer {adapter.auth_token}"}
        ws_url = f"ws://127.0.0.1:{adapter.bound_port}/api/v1/events"

        with patch.object(brain, "handle_incoming", side_effect=_slow_handle_incoming):
            async with (
                ws_connect(ws_url, additional_headers=headers, proxy=None) as ws,
                httpx.AsyncClient(base_url=base, timeout=10.0, trust_env=False) as client,
            ):
                chat_task = asyncio.create_task(
                    client.post("/api/v1/chat/send", json={"text": "在吗"}, headers=headers)
                )
                await asyncio.wait_for(entered_chat.wait(), timeout=3.0)

                # 独立并发协程发送的异步推送不应被当前聊天 capture 吞并
                async def _background_push() -> None:
                    await adapter.send_text_with_outcome(
                        target_id="owner",
                        text="后台异步提醒消息",
                        is_private=True,
                    )

                bg_task = asyncio.create_task(_background_push())
                await bg_task
                release_chat.set()

                resp = await chat_task
                self.assertEqual(resp.status_code, 200)
                body = resp.json()
                self.assertTrue(body["ok"])
                self.assertEqual(body["bubbles"], ["这是本轮聊天专属回复"])
                self.assertEqual(body["reply_text"], "这是本轮聊天专属回复")
                self.assertNotIn("后台异步提醒消息", body["reply_text"])

                # 两条消息均通过 WS 独立广播，异步推送未丢失
                ws_bubbles: list[str] = []
                while True:
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=0.5)
                    except TimeoutError:
                        break
                    ev = json.loads(raw)
                    if ev.get("type") == "chat_bubble":
                        ws_bubbles.append(str(ev["payload"].get("text", "")))
                self.assertIn("后台异步提醒消息", ws_bubbles)
                self.assertIn("这是本轮聊天专属回复", ws_bubbles)

    async def test_affect_changed_then_state_updated_preserves_contiguous_event_seq_invariant(
        self,
    ) -> None:
        """affect_changed 后紧跟 state_updated 时，序号严格连续且快照内层 event_seq 等于信封序号。"""
        brain, adapter, _ = _make_brain_and_adapter(self.root)
        self._track(brain, adapter)
        await adapter.start()

        base = f"http://127.0.0.1:{adapter.bound_port}"
        headers = {"Authorization": f"Bearer {adapter.auth_token}"}
        ws_url = f"ws://127.0.0.1:{adapter.bound_port}/api/v1/events"

        async with (
            ws_connect(ws_url, additional_headers=headers, proxy=None) as ws,
            httpx.AsyncClient(base_url=base, timeout=10.0, trust_env=False) as client,
        ):
            r = await client.post(
                "/api/v1/events/touch",
                json={"zone": "head", "gesture": "stroke"},
                headers=headers,
            )
            self.assertEqual(r.status_code, 200)
            self.assertTrue(r.json()["accepted"])

            received: list[dict[str, Any]] = []
            while True:
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=0.6)
                except TimeoutError:
                    break
                received.append(json.loads(raw))

            affect_events = [ev for ev in received if ev.get("type") == "affect_changed"]
            state_events = [ev for ev in received if ev.get("type") == "state_updated"]
            self.assertTrue(affect_events, f"expected affect_changed event, got {received}")
            self.assertTrue(state_events, f"expected state_updated event, got {received}")

            affect_ev = affect_events[-1]
            state_ev = state_events[-1]
            self.assertEqual(state_ev["event_seq"], affect_ev["event_seq"] + 1)
            self.assertEqual(state_ev["payload"]["event_seq"], state_ev["event_seq"])
            self.assertEqual(state_ev["payload"]["boot_id"], state_ev["boot_id"])

    async def test_turn_trace_recent_endpoint_auth_disabled_enabled_and_ws_summary(self) -> None:
        """P6B: GET /api/v1/trace/recent 鉴权、关闭态、开启态、WS 4字段摘要与 64KiB 上限守卫。"""
        brain, adapter, _ = _make_brain_and_adapter(
            self.root,
            reply_text="SENTINEL_REPLY_SECRET_TEXT_4433",
        )
        self._track(brain, adapter)
        await adapter.start()

        base = f"http://127.0.0.1:{adapter.bound_port}"
        headers = {"Authorization": f"Bearer {adapter.auth_token}"}
        ws_url = f"ws://127.0.0.1:{adapter.bound_port}/api/v1/events"

        async with httpx.AsyncClient(base_url=base, timeout=10.0, trust_env=False) as client:
            # 1. 鉴权红线：无 Bearer / 错误 Bearer / URL query ?token=... 均强拒 401
            self.assertEqual((await client.get("/api/v1/trace/recent")).status_code, 401)
            self.assertEqual(
                (
                    await client.get(
                        "/api/v1/trace/recent",
                        headers={"Authorization": "Bearer wrong-token"},
                    )
                ).status_code,
                401,
            )
            r_query_tok = await client.get(
                f"/api/v1/trace/recent?token={adapter.auth_token}&limit=10",
                headers=headers,
            )
            self.assertEqual(r_query_tok.status_code, 401)
            self.assertEqual(r_query_tok.json()["error"], "query_token_forbidden")

            # 非法 method 与非法 limit 均被拒绝
            self.assertEqual(
                (await client.post("/api/v1/trace/recent", headers=headers)).status_code, 405
            )
            for bad_lim in ("0", "-1", "abc", "201", "9" * 5000):
                r_bad = await client.get(f"/api/v1/trace/recent?limit={bad_lim}", headers=headers)
                self.assertEqual(r_bad.status_code, 400)
                self.assertEqual(r_bad.json()["error"], "invalid_limit")

            # 2. 默认关闭态返回 {"enabled": false, "items": []}
            r_off = await client.get("/api/v1/trace/recent?limit=10", headers=headers)
            self.assertEqual(r_off.status_code, 200)
            self.assertEqual(r_off.json(), {"enabled": False, "items": []})

            # 3. 热开启追踪：发一轮桌面私聊，校验 WS turn_traced 4 字段白名单 + HTTP 零正文返回
            brain.turn_trace_recorder.update_config(enabled=True, max_items=20)
            r_empty = await client.get("/api/v1/trace/recent?limit=10", headers=headers)
            self.assertEqual(r_empty.status_code, 200)
            self.assertEqual(r_empty.json(), {"enabled": True, "items": []})

            async with ws_connect(ws_url, additional_headers=headers, proxy=None) as ws:
                r_chat = await client.post(
                    "/api/v1/chat/send",
                    json={"text": "SENTINEL_USER_PROMPT_8899"},
                    headers=headers,
                )
                self.assertEqual(r_chat.status_code, 200)
                self.assertTrue(r_chat.json()["ok"])

                ws_events: list[dict[str, Any]] = []
                while True:
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=0.6)
                    except TimeoutError:
                        break
                    ws_events.append(json.loads(raw))

                traced_events = [ev for ev in ws_events if ev.get("type") == "turn_traced"]
                self.assertEqual(len(traced_events), 1)
                summary_payload = traced_events[0]["payload"]
                self.assertEqual(set(summary_payload.keys()), TURN_TRACE_WS_SUMMARY_KEYS)
                self.assertEqual(summary_payload["session_kind"], "desktop")
                self.assertEqual(summary_payload["send_outcome"], "SENT")
                self.assertIsInstance(summary_payload["total_ms"], (int, float))

                # 4. ws_hub 强制过滤 turn_traced 任何白名单外字段，且单帧超 64 KiB 自动降级
                adapter.bridge_server.broadcast_event(
                    "turn_traced",
                    {
                        "trace_id": "t_extra_1",
                        "session_kind": "group",
                        "send_outcome": "PASS",
                        "total_ms": 12.5,
                        "leaked_secret": "SHOULD_BE_STRIPPED",
                        "user_text": "SHOULD_BE_STRIPPED",
                    },
                )
                raw_filtered = await asyncio.wait_for(ws.recv(), timeout=1.0)
                ev_filtered = json.loads(raw_filtered)
                self.assertEqual(ev_filtered["type"], "turn_traced")
                self.assertEqual(set(ev_filtered["payload"].keys()), TURN_TRACE_WS_SUMMARY_KEYS)
                self.assertNotIn("SHOULD_BE_STRIPPED", raw_filtered)

                # 超 64 KiB 的帧经 ws_hub 自动降级为轻量失效事件
                adapter.bridge_server.broadcast_event(
                    "state_updated",
                    {"blobs": ["x" * 1800 for _ in range(45)]},
                )
                raw_oversize = await asyncio.wait_for(ws.recv(), timeout=1.0)
                raw_oversize_bytes = (
                    raw_oversize.encode("utf-8") if isinstance(raw_oversize, str) else raw_oversize
                )
                self.assertLessEqual(len(raw_oversize_bytes), DESKTOP_MAX_WS_PAYLOAD_BYTES)
                ev_oversize = json.loads(raw_oversize)
                self.assertEqual(ev_oversize["type"], "state_updated")
                self.assertTrue(ev_oversize["payload"]["invalidated"])
                self.assertEqual(ev_oversize["payload"]["reason"], "payload_too_large")

            # 5. GET /api/v1/trace/recent 返回完整结构化追踪且零正文/零密钥/零路径泄漏
            r_on = await client.get("/api/v1/trace/recent?limit=5", headers=headers)
            self.assertEqual(r_on.status_code, 200)
            body = r_on.json()
            self.assertTrue(body["enabled"])
            self.assertEqual(len(body["items"]), 1)
            item = body["items"][0]
            self.assertEqual(item["trace_id"], summary_payload["trace_id"])
            self.assertEqual(item["session_kind"], "desktop")
            self.assertEqual(item["send_outcome"], "SENT")
            serialized = json.dumps(body, ensure_ascii=False)
            for forbidden in (
                "SENTINEL_USER_PROMPT_8899",
                "SENTINEL_REPLY_SECRET_TEXT_4433",
                _FAKE_GEMINI_SECRET,
                adapter.auth_token,
                str(self.root),
            ):
                self.assertNotIn(forbidden, serialized)

        # 关闭适配器后自动解绑摘要监听器
        await adapter.close()
        self.assertEqual(brain.turn_trace_recorder._listeners, [])


if __name__ == "__main__":
    unittest.main()
