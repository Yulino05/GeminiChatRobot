"""LLM 领域任务子包：统一导出对话、识图、总结、抽取、联网搜索、结构化输出与向量化任务。"""

from __future__ import annotations

from core.llm_tasks.chat import (
    ChatToolLoopOutput,
    PreparedChatRequest,
    assemble_chat_request,
    handle_chat_reply_error,
    resolve_chat_reply_result,
    run_chat_reply_with_tools,
    run_chat_tool_rounds,
)
from core.llm_tasks.embedding import embed_texts
from core.llm_tasks.extraction import (
    extract_owner_memories,
    extract_profiles_and_relations,
    format_existing_owner_memories,
    validate_memory_items,
    validate_profile_items,
    validate_relation_items,
)
from core.llm_tasks.protocol import (
    ACTIVE_CHAT_ROUTE_STATS,
    ChatReplyResult,
    LLMTaskGateway,
    ToolCallRequest,
    ToolExecutor,
)
from core.llm_tasks.structured import (
    ensure_structured_response_completed,
    generate_structured_json,
    model_slot_for_operation,
    task_type_for_operation,
)
from core.llm_tasks.summary import build_chat_summary_prompt, summarize_chat
from core.llm_tasks.vision import describe_images
from core.llm_tasks.web_search import (
    build_interactive_search_request,
    build_raw_context_search_request,
    search_online,
)

__all__ = [
    "ACTIVE_CHAT_ROUTE_STATS",
    "ChatReplyResult",
    "ChatToolLoopOutput",
    "LLMTaskGateway",
    "PreparedChatRequest",
    "ToolCallRequest",
    "ToolExecutor",
    "assemble_chat_request",
    "build_chat_summary_prompt",
    "build_interactive_search_request",
    "build_raw_context_search_request",
    "describe_images",
    "embed_texts",
    "ensure_structured_response_completed",
    "extract_owner_memories",
    "extract_profiles_and_relations",
    "format_existing_owner_memories",
    "generate_structured_json",
    "handle_chat_reply_error",
    "model_slot_for_operation",
    "resolve_chat_reply_result",
    "run_chat_reply_with_tools",
    "run_chat_tool_rounds",
    "search_online",
    "summarize_chat",
    "task_type_for_operation",
    "validate_memory_items",
    "validate_profile_items",
    "validate_relation_items",
]
