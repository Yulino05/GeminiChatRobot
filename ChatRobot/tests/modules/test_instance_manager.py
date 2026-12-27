"""MUAI Phase 0 单元测试：预设蓝图、预览/封存/防篡改、跨平台 ID、适配器能力、配置与幂等迁移。"""

from __future__ import annotations

import os
import re
import stat
import tempfile
import unittest
from pathlib import Path

from adapters.base import AdapterCapabilities, PlatformAdapter
from adapters.napcat import NapCatAdapter
from core.config import PERSONAS_DIR, Settings
from core.identifiers import is_owner_dm
from core.memory import LATEST_SCHEMA_VERSION, MemoryStore, apply_migrations, get_schema_version
from core.persona import (
    InstanceManager,
    InstanceManagerError,
    SnapshotTamperedError,
    parse_preset_text,
)

_FORBIDDEN_PSYCH_RE = re.compile(r"本我|自我|超我|\b(?:Id|Ego|Superego)\b")
_FORBIDDEN_SLASH_COMMENT_RE = re.compile(r"(?m)(?:^|\s)//")
_FORBIDDEN_JSON_BLOCK_RE = re.compile(r"```\s*json\b", re.IGNORECASE)


class TestInstanceManager(unittest.TestCase):
    def test_jiqimao_preset_preview_and_lint_rules(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            instances_dir = Path(td) / "instances"
            mgr = InstanceManager(PERSONAS_DIR, instances_dir)

            self.assertIn("jiqimao", mgr.list_presets())
            preset = mgr.preview("jiqimao")

            self.assertEqual(preset.preset_id, "jiqimao")
            self.assertEqual(preset.version, "v0.4.0")
            self.assertEqual(preset.display_name, "暮暮")
            self.assertIn("暮暮", preset.aliases)
            self.assertEqual(preset.knobs.sleep_hours, (1, 8))
            self.assertAlmostEqual(preset.knobs.owner_dm_leniency, 0.75)
            self.assertTrue(preset.habits_section)
            self.assertTrue(preset.contrast_pairs_section)
            self.assertIn("对方：", preset.contrast_pairs_section)

            # preview 严禁创建正式实例目录或任何落盘文件
            self.assertFalse(instances_dir.exists())

            # 正则禁项扫描（MUAI_RULES.md）
            self.assertIsNone(_FORBIDDEN_PSYCH_RE.search(preset.body))
            self.assertIsNone(_FORBIDDEN_SLASH_COMMENT_RE.search(preset.body))
            self.assertIsNone(_FORBIDDEN_JSON_BLOCK_RE.search(preset.body))
            self.assertNotIn("你是「极其猫」", preset.body)

            # P1-P7 覆盖池均不超过 40 字且无数字分值或禁令腔
            for level in ("P1", "P2", "P3", "P4", "P5", "P6", "P7"):
                cues = preset.cue_overrides.get(level, ())
                self.assertGreaterEqual(len(cues), 2, f"{level} 缺少覆盖变体")
                for cue in cues:
                    self.assertLessEqual(len(cue), 40, f"{level} 短句超 40 字: {cue}")
                    self.assertIsNone(_FORBIDDEN_PSYCH_RE.search(cue))
                    self.assertNotIn("不要像客服", cue)
                    self.assertNotRegex(cue, r"(?:mood|energy|social_battery)\s*=")

    def test_seal_isolation_tamper_detection_and_legacy_db_copy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            personas_dir = root / "personas"
            instances_dir = root / "instances"
            src_persona_dir = personas_dir / "jiqimao"
            src_persona_dir.mkdir(parents=True)
            src_persona_file = src_persona_dir / "persona.md"
            src_persona_file.write_text(
                (PERSONAS_DIR / "jiqimao" / "persona.md").read_text(encoding="utf-8"),
                encoding="utf-8",
            )

            # 准备一份既有旧库
            legacy_db = root / "legacy_memory.db"
            legacy_store = MemoryStore(legacy_db)
            legacy_store.save_message(
                session_id="qq:group:100001",
                user_id="qq:user:20001",
                nickname="测试群友",
                role="user",
                content="历史聊天记录不能丢",
            )
            legacy_store.close()

            mgr = InstanceManager(personas_dir, instances_dir)
            sealed = mgr.seal("jiqimao", "jiqimao_main", legacy_db_path=legacy_db)

            self.assertTrue(sealed.snapshot_path.is_file())
            self.assertTrue((sealed.instance_dir / "knowledge" / "auto_learned").is_dir())
            self.assertTrue((sealed.instance_dir / "snapshots").is_dir())
            self.assertTrue((sealed.instance_dir / "memory.db").is_file())
            self.assertEqual(len(sealed.sha256), 64)

            # 重复封存同一实例必须报错
            with self.assertRaises(FileExistsError):
                mgr.seal("jiqimao", "jiqimao_main")

            # 修改源 persona.md 不影响已封存实例
            src_persona_file.write_text(
                src_persona_file.read_text(encoding="utf-8").replace("mood_baseline: 65", "mood_baseline: 20"),
                encoding="utf-8",
            )
            verified = mgr.verify_snapshot("jiqimao_main")
            self.assertEqual(verified.sha256, sealed.sha256)
            self.assertAlmostEqual(verified.preset.knobs.mood_baseline, 65.0)

            # 无损继承旧库数据
            inst_store = MemoryStore(sealed.instance_dir / "memory.db")
            try:
                recent = inst_store.get_recent_messages("qq:group:100001", limit=5)
                self.assertEqual(len(recent), 1)
                self.assertEqual(recent[0].content, "历史聊天记录不能丢")
            finally:
                inst_store.close()

            # 篡改 id_snapshot.md 必须触发校验异常
            os.chmod(sealed.snapshot_path, stat.S_IWRITE | stat.S_IREAD)
            tampered = sealed.snapshot_path.read_text(encoding="utf-8").replace("猫娘伙伴", "机器助手")
            sealed.snapshot_path.write_text(tampered, encoding="utf-8")
            with self.assertRaises(SnapshotTamperedError):
                mgr.verify_snapshot("jiqimao_main")

    def test_invalid_instance_id_and_frontmatter(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mgr = InstanceManager(PERSONAS_DIR, Path(td) / "instances")
            with self.assertRaises(InstanceManagerError):
                mgr.seal("jiqimao", "../escape")
            with self.assertRaises(InstanceManagerError):
                parse_preset_text("没有 frontmatter 的正文")

    def test_is_owner_dm_and_adapter_capabilities(self) -> None:
        owners = {"qq:user:10001", "tg:user:777"}
        self.assertTrue(is_owner_dm("qq:dm:10001", owners))
        self.assertTrue(is_owner_dm(-10001, {10001}))
        self.assertFalse(is_owner_dm("qq:group:10001", owners))
        self.assertFalse(is_owner_dm("qq:dm:99999", owners))
        self.assertFalse(is_owner_dm("tg:dm:10001", owners))
        self.assertTrue(is_owner_dm("tg:dm:777", owners))

        default_caps = PlatformAdapter.capabilities
        self.assertIsInstance(default_caps, AdapterCapabilities)
        self.assertFalse(default_caps.supports_proactive)
        self.assertFalse(default_caps.is_public_channel)
        self.assertFalse(default_caps.supports_markdown)
        self.assertIsNone(default_caps.proactive_window_hours)

        qq_caps = NapCatAdapter.capabilities
        self.assertTrue(qq_caps.supports_proactive)
        self.assertFalse(qq_caps.is_public_channel)
        self.assertFalse(qq_caps.supports_markdown)
        self.assertIsNone(qq_caps.proactive_window_hours)

    def test_idempotent_db_migrations_preserve_legacy_data(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "Memory.db"
            # 先模拟一份不含 schema_version 的 v0.3.1 旧库
            store1 = MemoryStore(db_path)
            store1.save_message(
                session_id="qq:dm:10001",
                user_id="qq:user:10001",
                nickname="主人",
                role="user",
                content="迁移前的消息",
            )
            store1.upsert_owner_memory(
                owner_id="qq:user:10001",
                category="偏好",
                content="喜欢拿铁",
                share_in_group=False,
            )
            self.assertEqual(store1.db.schema_version, LATEST_SCHEMA_VERSION)
            # 再次手动触发迁移，验证幂等
            ver_again = apply_migrations(store1.db.conn)
            self.assertEqual(ver_again, LATEST_SCHEMA_VERSION)
            store1.close()

            # 重新打开验证表结构完整且历史数据无损
            store2 = MemoryStore(db_path)
            try:
                self.assertEqual(get_schema_version(store2.db.conn), LATEST_SCHEMA_VERSION)
                tables = {
                    str(r["name"])
                    for r in store2.db.conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                for expected in ("schema_version", "global_state", "self_timeline", "interests", "media_cache"):
                    self.assertIn(expected, tables)

                msgs = store2.get_recent_messages("qq:dm:10001", limit=10)
                self.assertEqual(len(msgs), 1)
                self.assertEqual(msgs[0].content, "迁移前的消息")
                mems = store2.get_owner_memories(["qq:user:10001"], for_group=False)
                self.assertEqual(len(mems), 1)
                self.assertEqual(mems[0].content, "喜欢拿铁")
            finally:
                store2.close()

    def test_settings_phase0_fields_reload(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env_file = Path(td) / ".env"
            env_file.write_text(
                "\n".join(
                    [
                        "ACTIVE_INSTANCE_ID=jiqimao_main",
                        "OWNER_IDS=qq:user:12345,tg:user:888",
                        "GEMINI_MODEL=custom-chat-model",
                        "GEMINI_BG_MODEL=custom-bg-model",
                        "GEMINI_CHAT_TEMPERATURE=0.9",
                        "GEMINI_BG_TEMPERATURE=0.25",
                        "GEMINI_THINKING_LEVEL=low",
                        "GEMINI_BG_THINKING_LEVEL=medium",
                    ]
                ),
                encoding="utf-8",
            )
            cfg = Settings(env_path=env_file)
            self.assertEqual(cfg.active_instance_id, "jiqimao_main")
            self.assertEqual(cfg.active_instance_dir, cfg.instances_dir / "jiqimao_main")
            self.assertIn("qq:user:12345", cfg.owner_users)
            self.assertIn("tg:user:888", cfg.owner_users)
            self.assertEqual(cfg.gemini_model, "custom-chat-model")
            self.assertEqual(cfg.bg_model, "custom-bg-model")
            self.assertAlmostEqual(cfg.gemini_chat_temperature, 0.9)
            self.assertAlmostEqual(cfg.gemini_bg_temperature, 0.25)
            self.assertEqual(cfg.gemini_thinking_level, "low")
            self.assertEqual(cfg.gemini_bg_thinking_level, "medium")

    def test_seal_and_verify_plain_markdown_persona(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            personas_dir = root / "personas"
            instances_dir = root / "instances"
            persona_file = personas_dir / "mumu" / "persona.md"
            persona_file.parent.mkdir(parents=True, exist_ok=True)
            persona_file.write_text("你是「暮暮」，纯 Markdown 核心人设。\n", encoding="utf-8")

            mgr = InstanceManager(personas_dir, instances_dir)
            sealed = mgr.seal("mumu", "mumu_main")
            try:
                self.assertEqual(sealed.preset.preset_id, "mumu")
                self.assertEqual(sealed.preset.display_name, "暮暮")
                verified = mgr.verify_snapshot("mumu_main")
                self.assertEqual(verified.sha256, sealed.sha256)
                self.assertEqual(verified.preset.preset_id, "mumu")
                self.assertEqual(verified.preset.display_name, "暮暮")
            finally:
                if sealed.snapshot_path.exists():
                    os.chmod(sealed.snapshot_path, stat.S_IWRITE | stat.S_IREAD)


if __name__ == "__main__":
    unittest.main()
