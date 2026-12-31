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
from core.llm import GeminiLLM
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
                    llm = GeminiLLM(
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
                    failed = GeminiLLM(
                        settings,
                        token_ledger=ledger,
                        budget_store=store.token_budget,
                    )
                    failed._get_client = lambda: _FakeClient(  # type: ignore[method-assign]
                        _FakeModels(error=TimeoutError("private response must not be logged"))
                    )
                    with self.assertRaises(TimeoutError):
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
        self.assertEqual(rows[1]["error_category"], "TimeoutError")
        self.assertNotIn("private response", json.dumps(rows, ensure_ascii=False))
