"""极其猫本地测试与调试入口（无需登录真实 QQ 即可运行测试套件或交互模拟）。

单元测试与联调用例已按职责拆分至 `ChatRobot/tests/` 目录。

用法（在 ChatRobot 目录下运行）：
  1. 运行全部离线单元与端到端联调测试（无需 API Key、无需 NapCat）：
     python src/test_local.py unit [pattern]
     （等价于 `python -m unittest discover -s tests -v` 或 `pytest`）

  2. 终端模拟群聊（需在 .env 配置 GEMINI_API_KEY，可测人设、本地图片/GIF 识别、/总结）：
     python src/test_local.py chat

  3. 启动本地假 NapCat 服务器（配合另一个终端运行 python src/main.py 做端到端联调）：
     python src/test_local.py mock-napcat [group_id]
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, cast

_TOOLS_DIR = Path(__file__).resolve().parent
_CHATROBOT_ROOT = _TOOLS_DIR.parent
_SRC_DIR = _CHATROBOT_ROOT / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from core.memory import MemoryStore  # noqa: E402
from core.pacing import PreparedImage, _process_image_sync  # noqa: E402

BASE_DIR = _CHATROBOT_ROOT


# === 1. 模块化离线单元与端到端测试套件执行入口 ===
def run_unit_tests(pattern: str = "test_*.py", verbosity: int = 2) -> bool:
    """自动发现并执行 `ChatRobot/tests/` 下的模块化测试用例。"""
    tests_dir = BASE_DIR / "tests"
    if str(BASE_DIR) not in sys.path:
        sys.path.insert(0, str(BASE_DIR))

    loader = unittest.TestLoader()
    suite = loader.discover(
        start_dir=str(tests_dir),
        pattern=pattern,
        top_level_dir=str(BASE_DIR),
    )
    runner = unittest.TextTestRunner(verbosity=verbosity)
    result = runner.run(suite)
    if result.wasSuccessful():
        print(f"\n全部 {result.testsRun} 个测试用例通过！")
        return True
    return False


# === 2. 终端交互式模拟群聊（测试 Gemini 人设、本地表情包识别、/总结） ===
async def run_interactive_chat() -> None:
    from core.config import settings
    from core.llm import ModelGateway

    if not settings.gemini_api_key or settings.gemini_api_key == "your_gemini_api_key_here":
        print("错误：请先在根目录创建 .env 并填入有效的 GEMINI_API_KEY。")
        return

    test_db_path = BASE_DIR / "runtime" / "memory_test.db"
    store = MemoryStore(test_db_path)
    llm = ModelGateway(settings)
    session_id = "qq:group:100001"

    print("=" * 60)
    print(f"极其猫本地群聊模拟器（测试库: {test_db_path.name}，不影响正式 memory.db）")
    print("使用说明：")
    print("  - 直接输入文字：默认以「测试群友」身份和及其喵对话")
    print("  - 切换发言人：  小明: 晚上吃什么")
    print("  - 仅铺垫群聊（不触发回复）：在最前面加 ~ ，如 ~小红: 我刚下班")
    print("  - 发送本地图片/GIF：/img 图片路径 [附带文字]")
    print("  - 记住群友印象：    /记住 昵称 备注内容")
    print("  - 测试群聊总结：    /总结")
    print("  - 退出：            /exit")
    print("=" * 60)

    try:
        while True:
            raw = (await asyncio.to_thread(input, "\n[群聊输入] > ")).strip()
            if not raw:
                continue
            settings.reload_if_changed()
            if raw in {"/exit", "/quit"}:
                break

            if raw.startswith("/总结"):
                msgs = store.get_recent_messages(session_id, limit=80)
                print(f"\n[{settings.bot_name}] 正在翻看最近 {len(msgs)} 条记录...")
                summary = await llm.summarize_chat(
                    messages=msgs, scope_label=f"最近 {len(msgs)} 条消息"
                )
                print(f"\n[{settings.bot_name}]:\n{summary}")
                continue

            if raw.startswith("/记住"):
                parts = raw.split(maxsplit=2)
                if len(parts) < 3:
                    print("用法：/记住 昵称 备注内容")
                    continue
                nick, memo = parts[1], parts[2]
                fake_uid = f"qq:user:{abs(hash(nick)) % 1_000_000 + 10000}"
                store.upsert_user_profile(session_id, fake_uid, nick, memo)
                print(f"[{settings.bot_name}]: 记在小本本上啦喵~ 「{nick}」：{memo}")
                continue

            images: list[PreparedImage] = []
            silent_only = False
            sender = "测试群友"
            content = raw

            if raw.startswith("/img "):
                rest = raw[5:].strip()
                if rest.startswith('"') and '"' in rest[1:]:
                    end_idx = rest.index('"', 1)
                    img_path_str = rest[1:end_idx]
                    content = rest[end_idx + 1 :].strip() or "[发了一张图片/表情包]"
                else:
                    parts = rest.split(maxsplit=1)
                    img_path_str = parts[0]
                    content = parts[1].strip() if len(parts) > 1 else "[发了一张图片/表情包]"

                img_path = Path(img_path_str).expanduser()
                if not img_path.is_file():
                    print(f"找不到图片文件：{img_path}")
                    continue
                processed = await asyncio.to_thread(_process_image_sync, img_path.read_bytes())
                images.append(
                    PreparedImage(data=processed, mime_type="image/jpeg", source_url=str(img_path))
                )
            else:
                if content.startswith("~"):
                    silent_only = True
                    content = content[1:].strip()
                if ":" in content or "：" in content:
                    sep = "：" if "：" in content else ":"
                    maybe_nick, maybe_text = content.split(sep, 1)
                    if 1 <= len(maybe_nick.strip()) <= 12 and maybe_text.strip():
                        sender = maybe_nick.strip()
                        content = maybe_text.strip()

            fake_uid = f"qq:user:{abs(hash(sender)) % 1_000_000 + 10000}"
            row_id = store.save_message(
                session_id=session_id,
                user_id=fake_uid,
                nickname=sender,
                role="user",
                content=content,
            )

            if silent_only:
                print(f"  (已记录群聊背景消息 -> {sender}: {content})")
                continue

            recent = store.get_recent_messages(session_id, limit=settings.context_limit + 1)
            recent_without_current = [m for m in recent if m.id != row_id][
                -settings.context_limit :
            ]
            profiles = store.get_session_profiles(session_id)

            result = await llm.chat_reply_with_tools(
                recent_messages=recent_without_current,
                current_sender=sender,
                current_content=content,
                images=images,
                profiles=profiles,
                is_direct=True,
            )
            reply = result.text
            store.save_message(
                session_id=session_id,
                user_id="qq:user:99999",
                nickname=settings.bot_name,
                role="assistant",
                content=reply,
            )
            print(f"\n[{settings.bot_name}]: {reply}")
    finally:
        store.close()


def _inspect_prompt_report(scenario: str) -> tuple[dict[str, Any], bool]:
    """Build a synthetic prompt report through the production context functions."""
    from core.cognition import (
        CognitionSnapshot,
        ExpressionPlanner,
        FrozenGlobalStateSnapshot,
        FrozenStoredMessage,
        MemorySnapshot,
        PerceptionFrame,
    )
    from core.cognition.expression import MAX_DYNAMIC_TAIL_CHARS
    from core.config import DIALOGUE_CUE_TEMPLATE_PATH, LLM_PROMPTS_PATH, Settings
    from core.context_dedup import (
        SOURCE_DEEP_MEMORIES,
        SOURCE_RECENT_MESSAGES,
        SOURCE_SELF_KNOWLEDGE_NOTES,
        SOURCE_TIMELINE_EVENTS,
        deduplicate_context,
    )
    from core.llm_context import build_chat_prompt, format_history
    from core.memory import DeepMemory, render_living_memory_tail
    from core.memory.models import StoredMessage, TimelineEvent
    from core.persona.cue_renderer import DialogueCueRenderer, StateSlots, ToneCueResult
    from core.persona.instance_manager import PresetData
    from core.persona.state_math import PhysicalSignal
    from core.prompt_templates import DEFAULT_LLM_TEMPLATES, PromptTemplateManager
    from core.protocol import (
        AdapterCapabilities,
        MemoryReadScope,
        SessionScope,
        derive_channel_profile,
    )

    scenarios = {"owner_dm_low_battery", "group_normal", "public_bili"}
    if scenario not in scenarios:
        raise ValueError(f"未知场景 {scenario}，可选值为 {', '.join(sorted(scenarios))}")

    is_owner_dm = scenario == "owner_dm_low_battery"
    is_public = scenario == "public_bili"
    with tempfile.TemporaryDirectory(prefix="muai_prompt_inspect_") as temp_dir:
        root = Path(temp_dir)
        env_path = root / ".env"
        env_path.write_text("# synthetic inspect-prompt environment\n", encoding="utf-8")
        runtime_dir = root / "runtime"
        logs_dir = root / "logs"
        knowledge_dir = root / "knowledge"
        personas_dir = root / "personas"
        instances_dir = root / "instances"
        for directory in (runtime_dir, logs_dir, knowledge_dir, personas_dir, instances_dir):
            directory.mkdir(parents=True, exist_ok=True)
        persona_dir = personas_dir / "mumu"
        persona_dir.mkdir(parents=True, exist_ok=True)
        (persona_dir / "persona.md").write_text(
            "合成角色，只用于 inspect-prompt 离线透视。\n",
            encoding="utf-8",
        )

        settings = Settings(
            env_path=env_path,
            runtime_dir=runtime_dir,
            logs_dir=logs_dir,
            knowledge_dir=knowledge_dir,
            knowledge_db_path=runtime_dir / "knowledge.db",
            personas_dir=personas_dir,
            instances_dir=instances_dir,
            llm_prompts_path=LLM_PROMPTS_PATH,
            dialogue_cue_template_path=DIALOGUE_CUE_TEMPLATE_PATH,
        )
        settings.prompt_profile = "slim"
        templates = PromptTemplateManager(
            settings.llm_prompts_path,
            defaults=DEFAULT_LLM_TEMPLATES,
        )
        preset = PresetData(
            preset_id="synthetic_mumu",
            version="inspect",
            display_name="合成暮暮",
            habits_section="- 用简短自然的口语回复。",
            contrast_pairs_section="- 保持熟人聊天感。",
        )
        renderer = DialogueCueRenderer(settings.dialogue_cue_template_path)
        fixed_prefix = renderer.render_fixed_prefix(preset)
        fixed_prefix_sha256 = hashlib.sha256(fixed_prefix.encode("utf-8")).hexdigest()
        relation = (
            "public_readonly" if is_public else ("owner_dm" if is_owner_dm else "group_normal")
        )
        cue = ToneCueResult(
            level="P7" if is_public else ("P2" if is_owner_dm else "P7"),
            cue_id="inspect_v1",
            synthesized_tone_cue="合成态势，保持自然简短",
            length_and_energy_tendency="1 句自然口语",
            slots=StateSlots(
                impulse="mid",
                drain="social_low" if is_owner_dm else "none",
                relation=relation,
                reciprocity="normal",
            ),
        )
        synthetic_ts = 1_700_000_000
        platform = "bilibili" if is_public else "qq"
        session_id = (
            "bilibili:thread:synthetic"
            if is_public
            else ("qq:dm:synthetic" if is_owner_dm else "qq:group:synthetic")
        )
        user_id = "bilibili:user:synthetic" if is_public else "qq:user:synthetic"
        current_content = "请展示透视结果"
        history = [
            StoredMessage(
                id=1,
                session_id=session_id,
                message_id="synthetic-1",
                user_id=user_id,
                nickname="合成用户",
                role="user",
                content="合成历史消息：今天准备去买一杯冰美式咖啡",
                image_urls=[],
                image_caption="",
                created_at=synthetic_ts,
            )
        ]

        scope = SessionScope(
            platform=platform,
            session_id=session_id,
            target_id="synthetic",
            is_private=is_owner_dm,
            is_public_channel=is_public,
        )
        capabilities = AdapterCapabilities(is_public_channel=is_public)
        channel_profile = derive_channel_profile(capabilities, scope)
        owner_memory_context = (
            "[合成主人私密记忆] synthetic-private-sentinel" if is_owner_dm else ""
        )

        # 公域场景与 ReplyPipeline 保持一致：强制短路，跳过私域记忆与 context_dedup
        if is_public:
            public_timeline = (
                TimelineEvent(
                    id=202,
                    timestamp=synthetic_ts - 600,
                    sanitized_source_platform="public",
                    event_type="public_observation",
                    first_person_summary="今天在公开区看到一条有趣的手工教程",
                    source_ref_id="public:synthetic:1",
                    mood_tag="calm",
                ),
            )
            memory_snapshot = MemorySnapshot(
                read_scope=MemoryReadScope.PUBLIC_READONLY,
                timeline_events=public_timeline,
            )
            effective_timeline = public_timeline
            self_knowledge_context = ""
            living_memory_tail = ""
            dedup_summary: dict[str, Any] = {
                "kept_counts": {
                    SOURCE_RECENT_MESSAGES: len(history) + 1,
                    SOURCE_DEEP_MEMORIES: 0,
                    SOURCE_TIMELINE_EVENTS: len(public_timeline),
                    SOURCE_SELF_KNOWLEDGE_NOTES: 0,
                },
                "dropped_count": 0,
                "dropped_reasons": {},
            }
            rendered_base_tail = renderer.render_dynamic_tail(
                cue,
                public_timeline,
                is_public_channel=True,
                include_recent_memory=False,
            )
        else:
            raw_deep_memories = (
                DeepMemory(
                    id=101,
                    session_id=session_id,
                    subject_user_id=user_id,
                    category="habit",
                    content="合成历史消息：今天准备去买一杯冰美式咖啡",
                    source_candidate_id=None,
                    source_memory_ids=(),
                    affect_intensity=0.2,
                    recall_count=0,
                    retention_weight=0.8,
                    last_confirmed_at=synthetic_ts - 3600,
                    status="active",
                    expires_at=None,
                    created_at=synthetic_ts - 3600,
                    updated_at=synthetic_ts - 3600,
                ),
                DeepMemory(
                    id=102,
                    session_id=session_id,
                    subject_user_id=user_id,
                    category="preference",
                    content="synthetic-private-deep-memory：平时喜欢清淡低糖的乌龙茶",
                    source_candidate_id=None,
                    source_memory_ids=(),
                    affect_intensity=0.3,
                    recall_count=0,
                    retention_weight=0.9,
                    last_confirmed_at=synthetic_ts - 1800,
                    status="active",
                    expires_at=None,
                    created_at=synthetic_ts - 1800,
                    updated_at=synthetic_ts - 1800,
                ),
            )
            raw_timeline_events = (
                TimelineEvent(
                    id=201,
                    timestamp=synthetic_ts - 600,
                    sanitized_source_platform="qq",
                    event_type="chat_highlight",
                    first_person_summary="今天在群里聊了新出的独立游戏",
                    source_ref_id="qq:synthetic:1",
                    mood_tag="warm",
                ),
            )
            raw_self_knowledge_lines = (
                "- [general] 饮品记录：synthetic-private-deep-memory：平时喜欢清淡低糖的乌龙茶",
                "- [references] 离线调试：本地透视命令不会触发真实模型请求",
            )
            dedup_result = deduplicate_context(
                recent_messages=[*history, current_content],
                deep_memories=raw_deep_memories,
                timeline_events=raw_timeline_events,
                self_knowledge_lines=raw_self_knowledge_lines,
            )
            dedup_summary = dedup_result.to_redacted_summary()
            effective_timeline = dedup_result.timeline_events
            memory_snapshot = MemorySnapshot(
                read_scope=channel_profile.memory_read_scope,
                owner_memory_context=owner_memory_context,
                deep_memories=dedup_result.deep_memories,
                timeline_events=effective_timeline,
                allow_lore=True,
                allow_session_memes=True,
            )
            self_knowledge_context = "\n".join(dedup_result.self_knowledge_lines)
            living_memory_tail = render_living_memory_tail(cast(Any, memory_snapshot))
            rendered_base_tail = renderer.render_dynamic_tail(
                cue,
                effective_timeline,
                is_public_channel=False,
                include_recent_memory=bool(effective_timeline),
            )

        frame = PerceptionFrame(
            scope=scope,
            channel_profile=channel_profile,
            burst_sender="合成用户",
            clean_text=current_content,
            query_text=current_content,
            recent_messages=tuple(FrozenStoredMessage.from_message(m) for m in history),
            speaker_cards="合成用户（脱敏）",
            memory_snapshot=memory_snapshot,
            is_direct=True,
            is_private=is_owner_dm,
            is_owner_dm=is_owner_dm,
            current_sender_is_owner=is_owner_dm,
            primary_user_id=user_id,
            primary_nickname="合成用户",
        )
        state_snapshot = FrozenGlobalStateSnapshot(
            energy=30.0 if is_owner_dm else 80.0,
            social_battery=25.0 if is_owner_dm else 80.0,
            activity_mode="犯困" if is_owner_dm else "活跃",
        )
        burst_signal = PhysicalSignal(
            session_id=session_id,
            user_id=user_id,
            text=current_content,
            now_ts=synthetic_ts,
            is_owner_dm=is_owner_dm,
            is_public_channel=is_public,
            is_direct_call=True,
        )
        cognition = CognitionSnapshot(
            burst_signal=burst_signal,
            state_snapshot=state_snapshot,
            tone_cue=cue.synthesized_tone_cue,
            tone_cue_result=cue,
            relevant_timeline=effective_timeline,
            self_knowledge_context=self_knowledge_context,
        )
        expression_plan = ExpressionPlanner().plan(
            frame,
            cognition,
            slim_prompt=True,
            rendered_base_tail=rendered_base_tail,
            living_memory_tail=living_memory_tail,
            base_thinking_level=settings.gemini_thinking_level,
            enable_adaptive_thinking=settings.enable_adaptive_thinking,
            is_direct=frame.is_direct,
            is_question_mode=cognition.is_question_mode,
        )
        dynamic_tail = expression_plan.dynamic_tail_cue
        dynamic_tail_chars = len(dynamic_tail)
        dynamic_tail_within_cap = dynamic_tail_chars <= MAX_DYNAMIC_TAIL_CHARS
        effective_thinking_level = expression_plan.thinking_level or settings.gemini_thinking_level
        affect_cue_chars = len(expression_plan.affect_cue)

        prompt_data = build_chat_prompt(
            settings=settings,
            templates=templates,
            recent_messages=history,
            current_sender="合成用户",
            current_content=current_content,
            current_sender_is_owner=is_owner_dm,
            speaker_cards="合成用户（脱敏）",
            skill_context="",
            skill_guidance=expression_plan.effective_skill_guidance,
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
            is_private=is_owner_dm,
            allow_pass=expression_plan.allow_pass,
            available_stickers=list(expression_plan.available_stickers),
            catchphrase_hint=expression_plan.catchphrase_hint,
            attention_context_block="",
            owner_memory_context=owner_memory_context,
            changelog_context="",
            self_knowledge_context=self_knowledge_context,
            is_question_mode=expression_plan.is_question_mode,
            system_instruction_override=fixed_prefix,
            dynamic_tail_cue=dynamic_tail,
            function_declarations=(),
            native_contents=None,
            thinking_level_override=expression_plan.thinking_level,
            affect_length_guidance=expression_plan.affect_length_guidance,
            affect_max_output_tokens=expression_plan.affect_max_output_tokens,
        )
        history_text = format_history(history)
        contents_text = "\n\n".join(str(item) for item in prompt_data.contents)
        dedup_json = json.dumps(dedup_summary, ensure_ascii=False)
        private_markers = [
            "synthetic-private-sentinel",
            "[合成主人私密记忆]",
            "synthetic-private-deep-memory",
        ]
        redaction_forbidden_markers = [
            *private_markers,
            "合成用户",
            "冰美式",
            "乌龙茶",
            "独立游戏",
        ]
        leaked_in_public = [
            marker
            for marker in private_markers
            if (marker in contents_text or marker in dynamic_tail or marker in dedup_json)
        ]
        leaked_in_dedup = [
            f"dedup_summary:{marker}"
            for marker in redaction_forbidden_markers
            if marker in dedup_json
        ]
        if is_public:
            violations = [*leaked_in_public, *leaked_in_dedup]
            privacy_ok = not violations
        elif is_owner_dm:
            missing_owner = [
                f"missing:{marker}"
                for marker in ("synthetic-private-sentinel", "[合成主人私密记忆]")
                if marker not in contents_text
            ]
            violations = [*missing_owner, *leaked_in_dedup]
            privacy_ok = not violations
        else:
            violations = list(leaked_in_dedup)
            privacy_ok = not violations

        segments = {
            "fixed_prefix": fixed_prefix,
            "history": history_text,
            "dynamic_tail": dynamic_tail,
        }
        wire_payload = {
            "scenario": scenario,
            "system_instruction": fixed_prefix,
            "history": history_text,
            "dynamic_tail": dynamic_tail,
            "contents": contents_text,
        }
        text_chars = sum(len(text) for text in segments.values())
        report: dict[str, Any] = {
            "scenario": scenario,
            "fixed_prefix_sha256": fixed_prefix_sha256,
            "thinking_level": effective_thinking_level,
            "affect_cue_chars": affect_cue_chars,
            "dynamic_tail_chars": dynamic_tail_chars,
            "dynamic_tail_within_cap": dynamic_tail_within_cap,
            "dedup_summary": dedup_summary,
            "segments": {
                name: {
                    "chars": len(text),
                    "ratio": (len(text) / text_chars if text_chars else 0.0),
                    "preview": text[:240],
                }
                for name, text in segments.items()
            },
            "text_chars": text_chars,
            "wire_json_chars": len(
                json.dumps(wire_payload, ensure_ascii=False, separators=(",", ":"))
            ),
            "privacy_check": {"ok": privacy_ok, "violations": violations},
        }
        return report, privacy_ok


def run_inspect_prompt(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="离线透视生产 Prompt 上下文")
    parser.add_argument(
        "--scenario",
        default="group_normal",
        choices=("owner_dm_low_battery", "group_normal", "public_bili"),
    )
    args = parser.parse_args(argv)
    try:
        report, privacy_ok = _inspect_prompt_report(args.scenario)
    except Exception as exc:
        print(f"inspect-prompt 失败：{type(exc).__name__}")
        return 2

    print(f"场景：{report['scenario']}")
    print(f"固定前缀 SHA-256：{report['fixed_prefix_sha256']}")
    print(f"思考档位：{report['thinking_level']}")
    print(f"情绪味道字符数：{report['affect_cue_chars']}")
    print(
        f"动态尾部字符数：{report['dynamic_tail_chars']}"
        f"（上限内：{'是' if report['dynamic_tail_within_cap'] else '否'}）"
    )
    for name, segment in report["segments"].items():
        print(f"\n[{name}] 字符数={segment['chars']}")
        print(segment["preview"])
    print(f"\n纯文本字符数：{report['text_chars']}")
    print(f"整包 JSON 字符数：{report['wire_json_chars']}")
    print("隐私边界自检：通过" if privacy_ok else "隐私边界自检：失败")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if privacy_ok else 1


def run_verify_models(argv: list[str]) -> int:
    """离线只读校验本地感知 ONNX 模型清单与 SHA-256（退出码 0/1/2，严格零绝对路径输出）。"""
    from core.config import Settings
    from core.perception.manifest import verify_models_directory

    parser = argparse.ArgumentParser(
        prog="dev_cli.py verify-models",
        description="离线只读校验本地 ONNX 感知插件清单与 SHA-256（零模型加载、零路径泄漏）。",
    )
    parser.add_argument(
        "--models-dir",
        default=None,
        metavar="DIR",
        help="本地模型根目录（默认读取 Settings().local_models_dir）",
    )
    parser.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        help="以脱敏 JSON 格式输出各插件校验结果",
    )
    try:
        args = parser.parse_args(argv)
        if args.models_dir is not None and not str(args.models_dir).strip():
            parser.error("--models-dir cannot be empty")
    except SystemExit as exc:
        code = exc.code
        return int(code) if isinstance(code, int) else 2

    models_dir = (
        Path(str(args.models_dir).strip())
        if args.models_dir is not None
        else Settings().local_models_dir
    )
    results = verify_models_directory(models_dir)
    overall_ok = bool(results) and all(res.ok for res in results)
    plugins_payload = [
        {
            "plugin_id": res.plugin_id,
            "status": res.status,
            "model_version": res.model_version,
            "dim": res.dim,
            "file_count": res.file_count,
            "error_category": res.error_category,
        }
        for res in results
    ]
    report = {
        "schema_version": 1,
        "overall_ok": overall_ok,
        "plugins": plugins_payload,
    }

    if args.json_output:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        for item in plugins_payload:
            parts = [
                f"[{str(item['status']).upper()}]",
                str(item["plugin_id"]),
                f"version={item['model_version'] or '-'}",
                f"dim={item['dim'] if item['dim'] is not None else '-'}",
                f"files={item['file_count']}",
            ]
            if item["error_category"]:
                parts.append(f"error={item['error_category']}")
            print(" ".join(parts))
        print(f"[SUMMARY] overall_ok={'true' if overall_ok else 'false'}")

    return 0 if overall_ok else 1


# === 3. 本地假 NapCat OneBot v11 WebSocket 服务器（端到端测试 main.py） ===
async def run_mock_napcat(group_id: int) -> None:
    import websockets

    host, port = "127.0.0.1", 3001
    self_id = 999999999
    connected_clients: set[Any] = set()
    msg_cache: dict[int, dict[str, Any]] = {}
    msg_seq = 1000

    async def handler(ws: Any) -> None:
        connected_clients.add(ws)
        print(
            f"\n[MockNapCat] 机器人已连接！当前测试群号={group_id}（请确保 .env 的 ALLOWED_GROUPS 包含 {group_id}）"
        )
        await ws.send(
            json.dumps(
                {
                    "time": int(time.time()),
                    "self_id": self_id,
                    "post_type": "meta_event",
                    "meta_event_type": "lifecycle",
                    "sub_type": "connect",
                }
            )
        )
        try:
            async for raw in ws:
                data = json.loads(raw)
                action = data.get("action")
                params = data.get("params") or {}
                echo = data.get("echo")

                if action == "send_group_msg":
                    nonlocal msg_seq
                    msg_seq += 1
                    segs = params.get("message") or []
                    text = "".join(
                        str(s.get("data", {}).get("text", ""))
                        for s in segs
                        if isinstance(s, dict) and s.get("type") == "text"
                    )
                    print(f"\n[机器人回复 -> 群 {params.get('group_id')}]:\n{text}\n")
                    await ws.send(
                        json.dumps(
                            {
                                "status": "ok",
                                "retcode": 0,
                                "data": {"message_id": msg_seq},
                                "echo": echo,
                            }
                        )
                    )
                elif action == "get_msg":
                    target_id = int(params.get("message_id", 0))
                    cached = msg_cache.get(target_id)
                    await ws.send(
                        json.dumps(
                            {
                                "status": "ok" if cached else "failed",
                                "retcode": 0 if cached else 100,
                                "data": cached or {},
                                "echo": echo,
                            }
                        )
                    )
        finally:
            connected_clients.discard(ws)
            print("\n[MockNapCat] 机器人已断开连接。")

    async with websockets.serve(handler, host, port):
        print("=" * 60)
        print(f"Mock NapCat OneBot v11 服务器已启动: ws://{host}:{port}")
        print("请在另一个终端运行: python src/main.py")
        print(f"注意: .env 中请将 ALLOWED_GROUPS 设为包含 {group_id}")
        print("输入格式：直接输入文本将自动 @机器人 发送；输入 /exit 退出。")
        print("=" * 60)

        while True:
            text = (await asyncio.to_thread(input, "\n[发送模拟群消息] > ")).strip()
            if not text:
                continue
            if text in {"/exit", "/quit"}:
                break
            if not connected_clients:
                print("尚未检测到 main.py 连接，请先在另一个终端运行 python src/main.py")
                continue

            msg_seq += 1
            segments: list[dict[str, Any]] = []
            if not text.startswith("/"):
                segments.append({"type": "at", "data": {"qq": str(self_id)}})
            segments.append({"type": "text", "data": {"text": f" {text}" if segments else text}})

            event = {
                "time": int(time.time()),
                "self_id": self_id,
                "post_type": "message",
                "message_type": "group",
                "sub_type": "normal",
                "message_id": msg_seq,
                "group_id": group_id,
                "user_id": 123456,
                "sender": {"user_id": 123456, "nickname": "测试群友", "card": "测试群友"},
                "message": segments,
                "raw_message": text,
            }
            msg_cache[msg_seq] = event
            payload = json.dumps(event, ensure_ascii=False)
            await asyncio.gather(*(c.send(payload) for c in list(connected_clients)))


def main() -> None:
    mode = sys.argv[1].lower() if len(sys.argv) > 1 else "unit"
    if mode == "unit":
        pattern = sys.argv[2] if len(sys.argv) > 2 else "test_*.py"
        if not run_unit_tests(pattern=pattern):
            sys.exit(1)
    elif mode == "chat":
        asyncio.run(run_interactive_chat())
    elif mode == "mock-napcat":
        gid = int(sys.argv[2]) if len(sys.argv) > 2 and sys.argv[2].isdigit() else 100001
        asyncio.run(run_mock_napcat(gid))
    elif mode == "inspect-prompt":
        raise SystemExit(run_inspect_prompt(sys.argv[2:]))
    elif mode == "verify-models":
        raise SystemExit(run_verify_models(sys.argv[2:]))
    else:
        print(
            "未知模式，请使用: unit [pattern] | chat | mock-napcat | "
            "inspect-prompt --scenario public_bili | verify-models [--models-dir <dir>] [--json]"
        )
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
