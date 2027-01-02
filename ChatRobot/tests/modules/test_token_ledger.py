"""Token ledger persistence, redaction, and Gemini usage extraction tests."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import tests  # noqa: F401
from core.config import Settings
from core.llm import ModelGateway
from core.llm_providers import (
    EmbeddingResponse,
    LLMRequest,
    LLMResponse,
    ModelSlot,
    ProviderCapabilities,
    ProviderCapability,
    ProviderError,
    ProviderRouter,
    RoutedProviderError,
)
from core.memory import MemoryStore
from core.token_ledger import TokenLedger, TokenUsageRecord


class _FakeModels:
    def __init__(self, response: Any = None, error: Exception | None = None) -> None:
        self.response = response
        self.error = error

    async def generate_content(self, **_kwargs: Any) -> Any:
        if self.error is not None:
            raise self.error
        return self.response


class _FakeClient:
    def __init__(self, models: _FakeModels) -> None:
        self.aio = SimpleNamespace(models=models)


class TestTokenLedger(unittest.TestCase):
    def _record(self, ts: int = 1_704_067_200, **kwargs: Any) -> TokenUsageRecord:
        values: dict[str, Any] = {
            "ts": ts,
            "provider": "gemini",
            "task_type": "chat",
            "model": "test-model",
            "input_tokens": 10,
            "cached_tokens": 4,
            "output_tokens": 7,
            "latency_ms": 123,
        }
        values.update(kwargs)
        return TokenUsageRecord(**values)

    def test_writes_utc_daily_jsonl_and_redacts_sensitive_categories(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            ledger = TokenLedger(logs_dir=root)
            ledger.record(
                self._record(
                    error_category="api_key=should-not-be-written",
                    input_tokens=-5,
                )
            )
            path = root / "token_usage_2024-01-01.jsonl"
            row = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(row["ts"], 1_704_067_200)
            self.assertEqual(row["input_tokens"], 0)
            self.assertEqual(row["cached_tokens"], 4)
            self.assertEqual(row["error_category"], "redacted")
            self.assertNotIn("should-not-be-written", path.read_text(encoding="utf-8"))

    def test_disabled_ledger_does_not_create_files(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            TokenLedger(logs_dir=root, enabled=False).record(self._record())
            self.assertEqual(list(root.iterdir()), [])

    def test_concurrent_appends_are_complete_json_lines(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "ledger.jsonl"
            ledger = TokenLedger(path=path)
            with ThreadPoolExecutor(max_workers=8) as pool:
                list(pool.map(lambda index: ledger.record(self._record(ts=index)), range(100)))
            lines = path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 100)
            rows = [json.loads(line) for line in lines]
            self.assertEqual({row["ts"] for row in rows}, set(range(100)))

    def test_write_failure_is_silent(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            blocker = Path(temp_dir) / "occupied"
            blocker.write_text("file", encoding="utf-8")
            ledger = TokenLedger(logs_dir=blocker)
            ledger.record(self._record())

    def test_gemini_success_and_failure_records_usage(self) -> None:
        async def exercise() -> list[dict[str, object]]:
            with tempfile.TemporaryDirectory() as temp_dir:
                root = Path(temp_dir)
                env = root / ".env"
                env.write_text(
                    "GEMINI_API_KEY=test-key\nGEMINI_MODEL=test-model\n", encoding="utf-8"
                )
                ledger_path = root / "usage.jsonl"
                ledger = TokenLedger(path=ledger_path)
                settings = Settings(env_path=env, logs_dir=root / "logs")
                store = MemoryStore(root / "budget.db")
                try:
                    success_response = SimpleNamespace(
                        usage_metadata=SimpleNamespace(
                            prompt_token_count=11,
                            cached_content_token_count=5,
                            candidates_token_count=9,
                        )
                    )
                    llm = ModelGateway(
                        settings,
                        token_ledger=ledger,
                        budget_store=store.token_budget,
                    )
                    llm._get_client = lambda: _FakeClient(_FakeModels(success_response))  # type: ignore[method-assign]
                    await llm._generate_content(
                        model="test-model",
                        contents="hello",
                        config=None,
                        task_type="chat",
                    )
                    failed = ModelGateway(
                        settings,
                        token_ledger=ledger,
                        budget_store=store.token_budget,
                    )
                    failed._get_client = lambda: _FakeClient(  # type: ignore[method-assign]
                        _FakeModels(error=TimeoutError("private response must not be logged"))
                    )
                    with self.assertRaises(RoutedProviderError):
                        await failed._generate_content(
                            model="test-model",
                            contents="hello",
                            config=None,
                            task_type="summary",
                        )
                finally:
                    store.close()
                return [
                    json.loads(line)
                    for line in ledger_path.read_text(encoding="utf-8").splitlines()
                ]

        rows = asyncio.run(exercise())
        self.assertEqual(len(rows), 2)
        self.assertEqual(
            rows[0]["input_tokens"],
            11,
        )
        self.assertEqual(rows[0]["cached_tokens"], 5)
        self.assertEqual(rows[0]["output_tokens"], 9)
        self.assertTrue(rows[0]["ok"])
        self.assertFalse(rows[1]["ok"])
        self.assertEqual(rows[1]["error_category"], "timeout")
        self.assertNotIn("private response", json.dumps(rows, ensure_ascii=False))

    def test_failover_dual_attempt_and_total_failure_ledger_recording(self) -> None:
        class _ScriptedProvider:
            def __init__(
                self,
                name: str,
                *,
                model: str,
                embed_model: str,
                gen_outcomes: list[Any],
                embed_outcomes: list[Any] | None = None,
            ) -> None:
                self._name = name
                self._model = model
                self._embed_model = embed_model
                self._gen = list(gen_outcomes)
                self._emb = list(embed_outcomes or [])
                self._caps = ProviderCapabilities(
                    supports_chat=True,
                    supports_web_search=True,
                    supports_vision=True,
                    supports_structured_schema=True,
                    supports_tools=True,
                    supports_embeddings=True,
                    supports_thinking=True,
                    supports_prefix_cache=True,
                )

            @property
            def name(self) -> str:
                return self._name

            @property
            def capabilities(self) -> ProviderCapabilities:
                return self._caps

            def resolve_model(
                self, slot: ModelSlot | str = ModelSlot.CHAT, *, explicit_model: str = ""
            ) -> str:
                if explicit_model:
                    return explicit_model
                return self._embed_model if str(slot) == ModelSlot.EMBEDDING.value else self._model

            async def generate(self, request: LLMRequest) -> LLMResponse:
                del request
                outcome = self._gen.pop(0)
                if isinstance(outcome, BaseException):
                    raise outcome
                return outcome

            async def embed(
                self,
                texts: Any,
                *,
                model: str = "",
                output_dim: int = 768,
                task_type: str = "RETRIEVAL_DOCUMENT",
                model_slot: ModelSlot | str = ModelSlot.EMBEDDING,
            ) -> EmbeddingResponse:
                del texts, model, output_dim, task_type, model_slot
                outcome = self._emb.pop(0)
                if isinstance(outcome, BaseException):
                    raise outcome
                return outcome

            async def aclose(self) -> None:
                return None

        async def exercise() -> list[dict[str, object]]:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                env = root / ".env"
                env.write_text("GEMINI_API_KEY=test-key\n", encoding="utf-8")
                settings = Settings(env_path=env, logs_dir=root / "logs")
                ledger_path = root / "failover_ledger.jsonl"
                ledger = TokenLedger(path=ledger_path, enabled=True)
                store = MemoryStore(root / "budget.db")
                try:
                    primary = _ScriptedProvider(
                        "gemini",
                        model="gemini-chat-m",
                        embed_model="gemini-embed-m",
                        gen_outcomes=[
                            # 1) primary succeeds
                            LLMResponse(
                                text="p-ok",
                                usage={
                                    "prompt_token_count": 20,
                                    "cached_content_token_count": 5,
                                    "candidates_token_count": 10,
                                },
                                provider="gemini",
                                model="gemini-chat-m",
                            ),
                            # 2) primary fails -> fallback succeeds
                            ProviderError(
                                "server_error",
                                "primary 503",
                                provider="gemini",
                                model="gemini-chat-m",
                                capability=ProviderCapability.CHAT,
                            ),
                            # 3) both fail
                            ProviderError(
                                "timeout",
                                "primary timeout",
                                provider="gemini",
                                model="gemini-chat-m",
                                capability=ProviderCapability.CHAT,
                            ),
                        ],
                        embed_outcomes=[
                            ProviderError(
                                "rate_limit",
                                "primary 429",
                                provider="gemini",
                                model="gemini-embed-m",
                                capability=ProviderCapability.EMBEDDING,
                            ),
                        ],
                    )
                    fallback = _ScriptedProvider(
                        "openai_compat",
                        model="compat-chat-m",
                        embed_model="compat-embed-m",
                        gen_outcomes=[
                            # 2) fallback succeeds
                            LLMResponse(
                                text="fb-ok",
                                usage={
                                    "prompt_token_count": 30,
                                    "cached_content_token_count": 0,
                                    "candidates_token_count": 15,
                                },
                                provider="openai_compat",
                                model="compat-chat-m",
                            ),
                            # 3) fallback fails
                            ProviderError(
                                "network_error",
                                "fallback net err",
                                provider="openai_compat",
                                model="compat-chat-m",
                                capability=ProviderCapability.CHAT,
                            ),
                        ],
                        embed_outcomes=[
                            EmbeddingResponse(
                                vectors=((0.1, 0.2),),
                                usage={"prompt_token_count": 7},
                                provider="openai_compat",
                                model="compat-embed-m",
                            ),
                        ],
                    )
                    router = ProviderRouter(primary=primary, fallback=fallback, failure_threshold=5)
                    llm = ModelGateway(
                        settings,
                        token_ledger=ledger,
                        budget_store=store.token_budget,
                        router=router,
                    )

                    # Path 1: primary succeeds -> 1 ledger row
                    r1 = await llm.chat_reply_with_tools(
                        recent_messages=[], current_sender="甲", current_content="1"
                    )
                    self.assertEqual(r1.text, "p-ok")

                    # Path 2: primary fails + fallback succeeds -> 2 ledger rows
                    r2 = await llm.chat_reply_with_tools(
                        recent_messages=[], current_sender="甲", current_content="2"
                    )
                    self.assertEqual(r2.text, "fb-ok")

                    # Path 3: both fail -> 2 failed ledger rows
                    await llm.chat_reply_with_tools(
                        recent_messages=[], current_sender="甲", current_content="3"
                    )

                    # Embed failover: primary fails + fallback succeeds -> 2 ledger rows
                    vecs = await llm.embed_texts(["hello"], output_dim=2)
                    self.assertEqual(vecs, [[0.1, 0.2]])
                finally:
                    store.close()
                return [
                    json.loads(line)
                    for line in ledger_path.read_text(encoding="utf-8").splitlines()
                ]

        rows = asyncio.run(exercise())
        # 1 + 2 + 2 + 2 = 7 real attempts
        self.assertEqual(len(rows), 7)
        # Path 1
        self.assertEqual(
            (rows[0]["provider"], rows[0]["model"], rows[0]["ok"]),
            ("gemini", "gemini-chat-m", True),
        )
        self.assertEqual((rows[0]["input_tokens"], rows[0]["output_tokens"]), (20, 10))
        # Path 2
        self.assertEqual(
            (rows[1]["provider"], rows[1]["model"], rows[1]["ok"], rows[1]["error_category"]),
            ("gemini", "gemini-chat-m", False, "server_error"),
        )
        self.assertEqual(
            (
                rows[2]["provider"],
                rows[2]["model"],
                rows[2]["ok"],
                rows[2]["input_tokens"],
                rows[2]["output_tokens"],
            ),
            ("openai_compat", "compat-chat-m", True, 30, 15),
        )
        # Path 3
        self.assertEqual(
            (rows[3]["provider"], rows[3]["model"], rows[3]["ok"], rows[3]["error_category"]),
            ("gemini", "gemini-chat-m", False, "timeout"),
        )
        self.assertEqual(
            (rows[4]["provider"], rows[4]["model"], rows[4]["ok"], rows[4]["error_category"]),
            ("openai_compat", "compat-chat-m", False, "network_error"),
        )
        # Embed failover
        self.assertEqual(
            (rows[5]["provider"], rows[5]["model"], rows[5]["ok"], rows[5]["error_category"]),
            ("gemini", "gemini-embed-m", False, "rate_limit"),
        )
        self.assertEqual(
            (rows[6]["provider"], rows[6]["model"], rows[6]["ok"], rows[6]["input_tokens"]),
            ("openai_compat", "compat-embed-m", True, 7),
        )
