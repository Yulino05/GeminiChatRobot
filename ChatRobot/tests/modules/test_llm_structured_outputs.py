"""后台结构化输出、错误模型与失败水位线契约离线单元测试。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import tests  # noqa: F401
from core.config import Settings
from core.llm import GeminiLLM
from core.llm_error_reporter import LLMErrorReporter
from core.memory import MemoryStore, StoredMessage
from core.owner_memory import OwnerMemoryService
from core.profile_growth import ProfileGrowthService


class _FakeResponse:
    def __init__(self, text: str, finish_reason: str = "STOP") -> None:
        self.candidates = [
            SimpleNamespace(
                content=SimpleNamespace(
                    parts=[SimpleNamespace(text=text, thought=False)],
                ),
                finish_reason=finish_reason,
            )
        ]


class _FakeModels:
    def __init__(self, response: _FakeResponse) -> None:
        self.response = response
        self.calls: list[tuple[str, Any, Any]] = []

    async def generate_content(
        self, *, model: str, contents: object, config: object
    ) -> _FakeResponse:
        self.calls.append((model, contents, config))
        return self.response


class _FakeClient:
    def __init__(self, models: _FakeModels) -> None:
        self.aio = SimpleNamespace(models=models)


def _message(session_id: str, message_id: int = 1) -> StoredMessage:
    return StoredMessage(
        id=message_id,
        session_id=session_id,
        message_id=str(message_id),
        user_id="qq:user:20001",
        nickname="群友甲",
        role="user",
        content="最近喜欢听雨声",
        image_urls=[],
        image_caption="",
        created_at=1,
    )


class TestLLMStructuredOutputs(unittest.IsolatedAsyncioTestCase):
    def _llm(
        self, tmp: Path, response: _FakeResponse
    ) -> tuple[GeminiLLM, _FakeModels, MemoryStore]:
        env = tmp / ".env"
        env.write_text(
            "GEMINI_API_KEY=test-key\nGEMINI_MODEL=main-model\nGEMINI_BG_MODEL=bg-model\n",
            encoding="utf-8",
        )
        settings = Settings(env_path=env, logs_dir=tmp / "logs")
        store = MemoryStore(tmp / "budget.db")
        models = _FakeModels(response)
        reporter = LLMErrorReporter(logs_dir=tmp / "logs", get_api_key=lambda: "test-key")
        llm = GeminiLLM(settings, error_reporter=reporter, budget_store=store.token_budget)
        llm._get_client = lambda: _FakeClient(models)  # type: ignore[method-assign]
        return llm, models, store

    async def test_profile_empty_result_is_success_and_uses_native_schema(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            llm, models, store = self._llm(
                Path(td), _FakeResponse('{"profiles": [], "relations": []}')
            )
            try:
                result = await llm.extract_profiles_and_relations(
                    messages=[_message("qq:group:1")],
                    existing_profiles=[],
                    existing_relations=[],
                )
                self.assertEqual(result, {"profiles": [], "relations": []})
                config = models.calls[0][2]
                schema = config.response_schema
                self.assertEqual(schema["required"], ["profiles", "relations"])
                self.assertEqual(models.calls[0][0], "bg-model")
            finally:
                store.close()

    async def test_owner_max_tokens_failure_is_retryable_and_reports_bg_model(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            llm, _, store = self._llm(
                root, _FakeResponse('{"memories": [{"category":', "MAX_TOKENS")
            )
            try:
                result = await llm.extract_owner_memories(
                    messages=[_message("qq:dm:10001")],
                    existing_memories=[],
                    current_time_str="2026-12-27 12:00",
                )
                self.assertIsNone(result)
                rows = (root / "logs" / "llm_errors.jsonl").read_text(encoding="utf-8").splitlines()
                self.assertTrue(rows)
                event = json.loads(rows[-1])
                self.assertEqual(event["model"], "bg-model")
                self.assertIn("MAX_TOKENS", event["summary"])
            finally:
                store.close()

    async def test_missing_required_fields_are_local_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            llm, _, store = self._llm(
                Path(td), _FakeResponse('{"memories": [{"category": "偏好"}]}')
            )
            try:
                result = await llm.extract_owner_memories(
                    messages=[_message("qq:dm:10001")],
                    existing_memories=[],
                    current_time_str="2026-12-27 12:00",
                )
                self.assertIsNone(result)
            finally:
                store.close()

    async def test_owner_and_profile_failures_preserve_message_waterlines(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env = root / ".env"
            env.write_text(
                "OWNER_QQ=10001\nENABLE_OWNER_MEMORY=true\nAUTO_PROFILE_GROWTH=true\n",
                encoding="utf-8",
            )
            cfg = Settings(env_path=env)
            store = MemoryStore(root / "memory.db")
            try:

                class _FailingLLM:
                    async def extract_owner_memories(self, **_: Any) -> None:
                        return None

                    async def extract_profiles_and_relations(self, **_: Any) -> None:
                        return None

                failing = _FailingLLM()

                def discard_task(coro: Any) -> None:
                    close = getattr(coro, "close", None)
                    if close is not None:
                        close()

                owner = OwnerMemoryService(
                    cfg=cfg,
                    memory=store,
                    llm=cast(GeminiLLM, failing),
                    spawn_task=discard_task,
                )
                owner_sid = "qq:dm:10001"
                store.save_message(
                    session_id=owner_sid,
                    message_id=11,
                    user_id="qq:user:10001",
                    nickname="主人",
                    role="user",
                    content="保留这条待处理消息",
                )
                saved, scanned = await owner.sync_from_private(owner_sid, "qq:user:10001")
                self.assertEqual((saved, scanned), (0, 0))
                self.assertEqual(store.get_last_owner_mem_msg_id(owner_sid), 0)

                profile = ProfileGrowthService(
                    cfg=cfg,
                    memory=store,
                    llm=cast(GeminiLLM, failing),
                    spawn_task=discard_task,
                )
                profile_sid = "qq:group:1"
                for message_id in range(20, 28):
                    store.save_message(
                        session_id=profile_sid,
                        message_id=message_id,
                        user_id="qq:user:20001",
                        nickname="群友甲",
                        role="user",
                        content="有效发言",
                    )
                result = await profile.grow_session(profile_sid)
                self.assertEqual(result, (0, 0, 0))
                self.assertEqual(store.get_last_growth_msg_id(profile_sid), 0)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
