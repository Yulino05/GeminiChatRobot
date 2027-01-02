"""Gemini Function Calling 回合上限、降级和 systemInstruction 结构测试。"""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from typing import Any, cast

import tests  # noqa: F401
from core.config import Settings
from core.llm import ModelGateway, ToolCallRequest
from core.llm_context import build_chat_prompt
from core.llm_providers import ProviderCapability, ToolDefinition
from core.memory import MemoryStore
from core.prompt_templates import DEFAULT_LLM_TEMPLATES, PromptTemplateManager


class _FakeFunctionCall:
    def __init__(self, name: str) -> None:
        self.name = name
        self.args = {"query": "测试"}


class _FakePart:
    def __init__(self, *, text: str = "", function_call: object | None = None) -> None:
        self.text = text
        self.function_call = function_call
        self.thought = False


class _FakeContent:
    def __init__(self, parts: list[_FakePart]) -> None:
        self.parts = parts


class _FakeCandidate:
    def __init__(self, content: _FakeContent) -> None:
        self.content = content


class _FakeResponse:
    def __init__(self, parts: list[_FakePart]) -> None:
        self.candidates = [_FakeCandidate(_FakeContent(parts))]
        self.usage_metadata = None


class _FakeModels:
    def __init__(self, responses: list[_FakeResponse]) -> None:
        self.responses = responses
        self.calls: list[tuple[object, object]] = []

    async def generate_content(
        self, *, model: str, contents: object, config: object
    ) -> _FakeResponse:
        self.calls.append((contents, config))
        if not self.responses:
            return _FakeResponse([_FakePart(text="兜底回复")])
        return self.responses.pop(0)


class _FakeAio:
    def __init__(self, models: _FakeModels) -> None:
        self.models = models


class _FakeClient:
    def __init__(self, models: _FakeModels) -> None:
        self.aio = _FakeAio(models)


class TestLLMToolRounds(unittest.TestCase):
    def _llm(self, models: _FakeModels) -> ModelGateway:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        env_path = root / ".env"
        env_path.write_text("GEMINI_API_KEY=test-key\n", encoding="utf-8")
        settings = Settings(env_path=env_path)
        store = MemoryStore(root / "budget.db")
        self.addCleanup(store.close)
        llm = ModelGateway(settings, budget_store=store.token_budget)
        cast(Any, llm)._get_client = lambda: _FakeClient(models)
        return llm

    def test_tool_rounds_are_capped_at_two(self) -> None:
        models = _FakeModels(
            [
                _FakeResponse([_FakePart(function_call=_FakeFunctionCall("search_memory"))]),
                _FakeResponse([_FakePart(function_call=_FakeFunctionCall("search_memory"))]),
                _FakeResponse([_FakePart(function_call=_FakeFunctionCall("search_memory"))]),
            ]
        )
        llm = self._llm(models)
        executed: list[ToolCallRequest] = []

        async def execute(call: ToolCallRequest) -> dict[str, object]:
            executed.append(call)
            return {"ok": True, "result": "结果"}

        result = asyncio.run(
            llm.chat_reply_with_tools(
                recent_messages=[],
                current_sender="甲",
                current_content="查一下",
                function_declarations=[],
                tool_executor=execute,
                max_tool_rounds=99,
                system_instruction_override={
                    "role": "user",
                    "parts": [{"text": "固定前缀"}],
                },
            )
        )
        self.assertEqual(len(executed), 2)
        self.assertEqual(len(models.calls), 3)
        self.assertIn("固定前缀", str(getattr(models.calls[0][1], "system_instruction", "")))
        self.assertNotIn("role", str(getattr(models.calls[0][1], "system_instruction", "")))
        self.assertFalse(result.tool_calls)

    def test_empty_tool_result_returns_without_looping(self) -> None:
        models = _FakeModels(
            [_FakeResponse([_FakePart(function_call=_FakeFunctionCall("search_memory"))])]
        )
        llm = self._llm(models)

        async def execute(_call: ToolCallRequest) -> None:
            return None

        result = asyncio.run(
            llm.chat_reply_with_tools(
                recent_messages=[],
                current_sender="甲",
                current_content="查一下",
                tool_executor=execute,
            )
        )
        self.assertEqual(len(models.calls), 1)
        self.assertFalse(result.tool_calls)
        self.assertTrue(result.text)

    def test_empty_function_declarations_do_not_transmit_tools(self) -> None:
        models = _FakeModels([_FakeResponse([_FakePart(text="收到")])])
        llm = self._llm(models)
        asyncio.run(
            llm.chat_reply_with_tools(
                recent_messages=[],
                current_sender="甲",
                current_content="你好",
                function_declarations=(),
            )
        )
        self.assertIsNone(getattr(models.calls[0][1], "tools", None))

    def test_native_slim_sticker_hint_is_one_line(self) -> None:
        models = _FakeModels([_FakeResponse([_FakePart(text="收到")])])
        llm = self._llm(models)
        asyncio.run(
            llm.chat_reply_with_tools(
                recent_messages=[],
                current_sender="甲",
                current_content="你好",
                available_stickers=["委屈", "贴贴", "震惊"],
                native_contents=[{"role": "user", "parts": [{"text": "你好"}]}],
                system_instruction_override="固定前缀",
            )
        )
        rendered = str(models.calls[0][0])
        self.assertIn("[表情包可用：委屈/贴贴/震惊]", rendered)
        self.assertNotIn("顺毛呼噜", rendered)

    def test_one_sentence_profiles_disable_multi_bubble_guidance(self) -> None:
        models = _FakeModels([_FakeResponse([_FakePart(text="收到")])])
        llm = self._llm(models)
        llm.settings.split_reply_bubbles = True
        asyncio.run(
            llm.chat_reply_with_tools(
                recent_messages=[],
                current_sender="甲",
                current_content="好呀",
                is_direct=True,
                native_contents=[{"role": "user", "parts": [{"text": "好呀"}]}],
                system_instruction_override="固定前缀",
            )
        )
        rendered = str(models.calls[0][0])
        self.assertIn("【字数控制：极简回复】", rendered)
        self.assertNotIn("【多气泡习惯】", rendered)

    def test_native_slim_scene_collapses_trigger_and_marks_owner(self) -> None:
        models = _FakeModels([_FakeResponse([_FakePart(text="收到")])])
        llm = self._llm(models)
        llm.settings.prompt_profile = "slim"
        asyncio.run(
            llm.chat_reply_with_tools(
                recent_messages=[],
                current_sender="主公(ID:qq:user:10001)",
                current_content="当前问题",
                current_sender_is_owner=True,
                is_direct=True,
                native_contents=[{"role": "user", "parts": [{"text": "历史流末尾：当前问题"}]}],
                system_instruction_override="固定前缀",
            )
        )
        rendered = str(models.calls[0][0])
        self.assertIn("【回复场景】主人", rendered)
        self.assertNotIn("【当前触发消息】", rendered)
        self.assertNotIn("群友「主公", rendered)

    def test_neutral_tool_definitions_flow_through_chat_prompt_and_llm(self) -> None:
        models = _FakeModels([_FakeResponse([_FakePart(text="收到")])])
        llm = self._llm(models)
        neutral_decl = ToolDefinition(
            name="search_memory",
            description="检索记忆",
            parameters={
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            },
        )
        prompt_data = build_chat_prompt(
            settings=llm.settings,
            templates=PromptTemplateManager(
                llm.settings.llm_prompts_path,
                defaults=DEFAULT_LLM_TEMPLATES,
            ),
            recent_messages=[],
            current_sender="甲",
            current_content="帮我查一下",
            current_sender_is_owner=False,
            speaker_cards="",
            skill_context="",
            skill_guidance="",
            skill_temperature=None,
            skill_min_output_tokens=0,
            knowledge_context="",
            meme_context="",
            is_knowledge_query=False,
            images=(),
            quoted_context="",
            profiles=(),
            relations=(),
            is_direct=True,
            is_private=False,
            allow_pass=False,
            available_stickers=(),
            catchphrase_hint="",
            attention_context_block="",
            owner_memory_context="",
            changelog_context="",
            self_knowledge_context="",
            is_question_mode=False,
            system_instruction_override="固定前缀",
            dynamic_tail_cue="",
            function_declarations=[neutral_decl],
            native_contents=None,
        )
        self.assertEqual(prompt_data.tools, (neutral_decl,))
        req = prompt_data.to_llm_request()
        self.assertEqual(req.effective_capability(), ProviderCapability.CHAT)
        self.assertEqual(req.tools, (neutral_decl,))
        self.assertEqual(req.system_instruction, "固定前缀")

        asyncio.run(
            llm.chat_reply_with_tools(
                recent_messages=[],
                current_sender="甲",
                current_content="帮我查一下",
                function_declarations=cast(Any, [neutral_decl]),
                system_instruction_override="固定前缀",
            )
        )
        sent_tools: Any = getattr(models.calls[0][1], "tools", None)
        self.assertIsNotNone(sent_tools)
        self.assertEqual(sent_tools[0].function_declarations[0].name, "search_memory")


if __name__ == "__main__":
    unittest.main()
