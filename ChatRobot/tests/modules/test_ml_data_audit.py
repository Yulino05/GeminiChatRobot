"""v0.6.2 Phase 6 离线单元测试：数据轨 D1 只读计数盘点工具（WAL 源库零改动、历史 B 站与 QQ 群聊分离、隐私零泄漏守卫与退出码契约）。"""

from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tools.ml_data_audit import (
    AUDIT_TABLE_COUNT_KEYS,
    EXIT_AUDIT_ERROR,
    EXIT_OK,
    EXIT_USAGE_ERROR,
    audit_database,
    main,
)

import tests  # noqa: F401
from core.memory import LATEST_SCHEMA_VERSION, MemoryStore, ScopeRuntimeState

CHATROBOT_ROOT = Path(__file__).resolve().parents[2]
AUDIT_SCRIPT_PATH = CHATROBOT_ROOT / "tools" / "ml_data_audit.py"


class TestMlDataAuditPhase6(unittest.TestCase):
    def _populate_mixed_sample_db(self, db_path: Path) -> tuple[list[str], sqlite3.Connection]:
        """构造开启 WAL 模式、包含未 checkpoint WAL 帧及各类敏感标记文本/ID 的混合样本库。

        返回 `(forbidden_privacy_markers, active_writer_conn)`：保持 `active_writer_conn` 打开以维持真实 `.db-wal` 存在。
        """
        store = MemoryStore(db_path)
        try:
            # 1. QQ 群聊 1（3 条用户消息 + 1 条机器人回复）：含 <4, >=4, >=15 三档长度
            store.save_message(
                session_id="qq:group:778899111",
                user_id="qq:user:223344551",
                nickname="绝密昵称_甲舰长",
                role="user",
                content="短",  # len=1 (<4)
                message_id="m1",
                created_at=1_766_900_100,
            )
            store.save_message(
                session_id="qq:group:778899111",
                user_id="qq:user:223344552",
                nickname="绝密昵称_乙队员",
                role="user",
                content="敏感正文_中等长度测试",  # len=11 (>=4, <15)
                message_id="m2",
                created_at=1_766_900_200,
            )
            store.save_message(
                session_id="qq:group:778899111",
                user_id="qq:user:223344551",
                nickname="绝密昵称_甲舰长",
                role="user",
                content="敏感正文_这是一条超过十五个字符的完整群聊测试消息内容",  # len>=15
                message_id="m3",
                created_at=1_766_986_500,
            )
            store.save_message(
                session_id="qq:group:778899111",
                user_id="qq:user:998877660",
                nickname="暮暮机器人",
                role="assistant",
                content="敏感回复_机器人在群里的发言不应计入用户训练语料",
                message_id="m4",
                created_at=1_766_986_510,
            )

            # 2. QQ 群聊 2（1 条用户消息，验证 G1/G2 排名顺序且绝不暴露群号）
            store.save_message(
                session_id="qq:group:665544222",
                user_id="qq:user:223344553",
                nickname="绝密昵称_丙群友",
                role="user",
                content="敏感正文_第二群消息样本",  # len=12 (>=4)
                message_id="m5",
                created_at=1_766_986_600,
            )

            # 3. QQ 主人私聊（绝不计入群聊训练语料）
            store.save_message(
                session_id="qq:dm:109876543",
                user_id="qq:user:109876543",
                nickname="绝密主人真名",
                role="user",
                content="绝密私聊原话_严禁外泄",
                message_id="m6",
                created_at=1_766_986_700,
            )

            # 4. 历史 B 站 bilibili:group:<oid> 旧记录 + v0.6.2 bilibili:thread:<opaque_key> 新记录
            store.save_message(
                session_id="bilibili:group:987654321",
                user_id="bilibili:user:345678912",
                nickname="B站历史评论用户",
                role="user",
                content="历史公域评论正文_超过十五个字符但绝不能混入QQ群聊统计",
                message_id="b_old_1",
                created_at=1_766_900_300,
            )
            store.save_message(
                session_id="bilibili:thread:bili-msg-opaqueKey01",
                user_id="bilibili:user:345678913",
                nickname="B站新线程用户",
                role="user",
                content="新公域线程评论正文_神秘暗号XYZ",
                message_id="b_new_1",
                created_at=1_766_986_800,
            )

            # 5. 其余被统计表均写入带隐私标记词的数据
            store.save_summary(
                session_id="qq:group:778899111",
                start_time=1_766_900_000,
                end_time=1_766_900_500,
                summary_text="绝密摘要正文_SUMMARY_SECRET",
            )
            store.timeline.add_event(
                event_type="watched_video",
                first_person_summary="绝密时间线感想_TIMELINE_SECRET",
                sanitized_source_platform="public",
                source_ref_id="video:bili:BV1SECRET999",
                timestamp=1_766_900_400,
            )
            store.timeline.add_event(
                event_type="daily_reflection",
                first_person_summary="绝密夜间反思_REFLECTION_SECRET",
                sanitized_source_platform="qq",
                timestamp=1_766_980_000,
            )
            store.upsert_owner_memory(
                owner_id="qq:user:109876543",
                category="隐私",
                content="绝密主人记忆_OWNER_MEM_SECRET",
                share_in_group=False,
            )
            store.upsert_user_profile(
                session_id="qq:group:778899111",
                user_id="qq:user:223344551",
                nickname="绝密昵称_甲舰长",
                memo="绝密档案备注_PROFILE_MEMO_SECRET",
            )
            store.assets.save_media_cache(
                "video:bili:BV1SECRET999",
                {"title": "绝密缓存视频标题_MEDIA_SECRET"},
            )
            store.runtime_state.save_state(
                ScopeRuntimeState(
                    session_id="bilibili:feed:risk_global",
                    daily_quota_date="2026-12-28",
                    daily_quota_used=2,
                    last_trip_reason="绝密熔断备注_TRIP_SECRET",
                    updated_at=1_766_986_900,
                )
            )
            store.runtime_state.claim_outbound_intent(
                intent_key="bili_approval:SEC999",
                platform="bilibili",
                session_id="bilibili:thread:bili-msg-opaqueKey01",
                now_ts=1_766_986_900,
            )
        finally:
            store.close()

        # 重新打开一个 WAL 写连接并写入一条尚未 checkpoint 到主库文件的帧，确保 .db-wal 活跃存在
        live_conn = sqlite3.connect(str(db_path))
        live_conn.execute("PRAGMA journal_mode=WAL;")
        live_conn.execute("PRAGMA wal_autocheckpoint=0;")
        live_conn.execute(
            """
            INSERT INTO messages (session_id, message_id, user_id, nickname, role, content, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "qq:group:778899111",
                "m_wal_uncheckpointed",
                "qq:user:223344559",
                "绝密WAL昵称",
                "user",
                "敏感WAL正文_仅存在于WAL未刷回主文件的帧",
                1_766_986_950,
            ),
        )
        live_conn.commit()

        forbidden_markers = [
            "778899111",
            "665544222",
            "109876543",
            "987654321",
            "223344551",
            "223344552",
            "223344553",
            "223344559",
            "998877660",
            "345678912",
            "345678913",
            "bili-msg-opaqueKey01",
            "BV1SECRET999",
            "SEC999",
            "绝密昵称",
            "绝密WAL昵称",
            "暮暮机器人",
            "绝密主人真名",
            "B站历史评论用户",
            "B站新线程用户",
            "敏感正文",
            "敏感WAL正文",
            "敏感回复",
            "绝密私聊原话",
            "历史公域评论正文",
            "新公域线程评论正文",
            "神秘暗号XYZ",
            "SUMMARY_SECRET",
            "TIMELINE_SECRET",
            "REFLECTION_SECRET",
            "OWNER_MEM_SECRET",
            "PROFILE_MEMO_SECRET",
            "MEDIA_SECRET",
            "TRIP_SECRET",
        ]
        return forbidden_markers, live_conn

    def test_wal_readonly_backup_separation_and_privacy_zero_leak_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_path = root / "sample_memory.db"
            wal_path = Path(f"{db_path}-wal")

            def _fixed_date(ts: int) -> str:
                return "2026-12-27" if ts < 1_766_950_000 else "2026-12-28"

            forbidden_markers, live_conn = self._populate_mixed_sample_db(db_path)
            try:
                self.assertTrue(wal_path.exists(), "样本库必须处于真实活跃 WAL 模式")

                # 将源库与 WAL 的 mtime 回拨，以便精确检测任何意外写触碰
                pinned_mtime = 1_700_000_000
                os.utime(db_path, (pinned_mtime, pinned_mtime))
                os.utime(wal_path, (pinned_mtime, pinned_mtime))
                db_bytes_before = hashlib.sha256(db_path.read_bytes()).hexdigest()
                wal_bytes_before = hashlib.sha256(wal_path.read_bytes()).hexdigest()
                files_before = sorted(p.name for p in root.iterdir())

                # 1. API 调用验证 + JSON / 人类可读双模式输出验证
                report = audit_database(db_path, local_date_fn=_fixed_date)
                out_json = io.StringIO()
                err_json = io.StringIO()
                code_json = main(
                    ["--db", str(db_path), "--json"],
                    stdout=out_json,
                    stderr=err_json,
                    local_date_fn=_fixed_date,
                )
                self.assertEqual(code_json, EXIT_OK)
                self.assertEqual(err_json.getvalue(), "")

                out_human = io.StringIO()
                err_human = io.StringIO()
                code_human = main(
                    ["--db", str(db_path)],
                    stdout=out_human,
                    stderr=err_human,
                    local_date_fn=_fixed_date,
                )
                self.assertEqual(code_human, EXIT_OK)
                self.assertEqual(err_human.getvalue(), "")

                # 2. 真实子进程 CLI 调用（覆盖命令行入口）
                proc = subprocess.run(
                    [sys.executable, str(AUDIT_SCRIPT_PATH), "--db", str(db_path), "--json"],
                    cwd=str(CHATROBOT_ROOT),
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, EXIT_OK, msg=proc.stderr)

                # 3. 验证源库与 WAL 的字节哈希、mtime 及目录文件列表 100% 未被改动
                self.assertEqual(db_path.stat().st_mtime, pinned_mtime)
                self.assertEqual(wal_path.stat().st_mtime, pinned_mtime)
                self.assertEqual(
                    hashlib.sha256(db_path.read_bytes()).hexdigest(),
                    db_bytes_before,
                )
                self.assertEqual(
                    hashlib.sha256(wal_path.read_bytes()).hexdigest(),
                    wal_bytes_before,
                )
                self.assertEqual(sorted(p.name for p in root.iterdir()), files_before)

                # 4. 验证 JSON 顶层键与分组计数（历史 bilibili:group:<oid> 与 qq:group:* 完全分离，且包含 WAL 帧）
                payload = json.loads(out_json.getvalue())
                expected_top_keys = {
                    "schema_version",
                    "messages_by_platform_kind_role",
                    "usable_group_text",
                    "daily_qq_group_user_messages",
                    "qq_group_size_ranks",
                    "table_counts",
                    "timeline_by_type",
                }
                self.assertEqual(set(payload.keys()), expected_top_keys)
                self.assertEqual(payload["schema_version"], LATEST_SCHEMA_VERSION)
                self.assertEqual(report.schema_version, LATEST_SCHEMA_VERSION)

                buckets = {
                    (b["platform"], b["session_kind"], b["role"]): b
                    for b in payload["messages_by_platform_kind_role"]
                }
                # QQ 群聊用户消息：群 1 共 4 条（含未 checkpoint 的 WAL 帧 1 条）+ 群 2 共 1 条 = 5 条，2 个群，4 名用户
                self.assertEqual(
                    buckets[("qq", "group", "user")],
                    {
                        "platform": "qq",
                        "session_kind": "group",
                        "role": "user",
                        "rows": 5,
                        "distinct_sessions": 2,
                        "distinct_users": 4,
                    },
                )
                self.assertEqual(buckets[("qq", "group", "assistant")]["rows"], 1)
                self.assertEqual(buckets[("qq", "dm", "user")]["rows"], 1)
                # 历史 bilibili:group:<oid> 与新 bilibili:thread:<opaque_key> 均独立于 qq:group
                self.assertEqual(
                    buckets[("bilibili", "group", "user")],
                    {
                        "platform": "bilibili",
                        "session_kind": "group",
                        "role": "user",
                        "rows": 1,
                        "distinct_sessions": 1,
                        "distinct_users": 1,
                    },
                )
                self.assertEqual(
                    buckets[("bilibili", "thread", "user")],
                    {
                        "platform": "bilibili",
                        "session_kind": "thread",
                        "role": "user",
                        "rows": 1,
                        "distinct_sessions": 1,
                        "distinct_users": 1,
                    },
                )

                usable_by_plat = {u["platform"]: u for u in payload["usable_group_text"]}
                # QQ 群聊 5 条用户消息中：1 条长度 1（<4），其余 4 条 >=4，其中 2 条 >=15
                self.assertEqual(
                    usable_by_plat["qq"],
                    {
                        "platform": "qq",
                        "total_rows": 5,
                        "len_ge_4": 4,
                        "len_ge_15": 2,
                    },
                )
                # 历史 bilibili:group 单独归在 bilibili 平台下，不混入 qq
                self.assertEqual(
                    usable_by_plat["bilibili"],
                    {
                        "platform": "bilibili",
                        "total_rows": 1,
                        "len_ge_4": 1,
                        "len_ge_15": 1,
                    },
                )

                # QQ 群规模匿名排名仅含 QQ 群用户消息（群 1=4 条 -> G1，群 2=1 条 -> G2）
                self.assertEqual(
                    payload["qq_group_size_ranks"],
                    [
                        {"rank_label": "G1", "rows": 4},
                        {"rank_label": "G2", "rows": 1},
                    ],
                )
                self.assertEqual(
                    payload["daily_qq_group_user_messages"],
                    [
                        {"local_date": "2026-12-27", "rows": 2},
                        {"local_date": "2026-12-28", "rows": 3},
                    ],
                )

                self.assertEqual(tuple(payload["table_counts"].keys()), AUDIT_TABLE_COUNT_KEYS)
                self.assertEqual(
                    payload["table_counts"],
                    {
                        "summaries": 1,
                        "self_timeline": 2,
                        "owner_memories": 1,
                        "user_profiles": 1,
                        "media_cache": 1,
                        "scope_runtime_state": 1,
                        "outbound_intents": 1,
                    },
                )
                self.assertEqual(
                    payload["timeline_by_type"],
                    {
                        "daily_reflection": 1,
                        "watched_video": 1,
                    },
                )

                # 5. 隐私硬红线守卫：标准输出（人类可读）、内存 JSON 与子进程 JSON 中严禁出现任何标记词或原始 ID
                combined_outputs = "\n".join(
                    [
                        out_json.getvalue(),
                        out_human.getvalue(),
                        proc.stdout,
                        proc.stderr,
                    ]
                )
                for marker in forbidden_markers:
                    self.assertNotIn(
                        marker,
                        combined_outputs,
                        msg=f"D1 盘点输出泄漏了敏感正文/昵称或原始 ID: {marker!r}",
                    )
            finally:
                live_conn.close()

    def test_exit_codes_for_missing_file_bad_args_and_corrupted_db(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            missing_db = root / "does_not_exist.db"

            # 1. 参数缺失或非法参数 -> 退出码 2
            out, err = io.StringIO(), io.StringIO()
            self.assertEqual(main([], stdout=out, stderr=err), EXIT_USAGE_ERROR)
            self.assertEqual(
                main(["--unknown-flag"], stdout=io.StringIO(), stderr=io.StringIO()),
                EXIT_USAGE_ERROR,
            )

            # 2. 目标文件不存在或传入目录 -> 退出码 2
            self.assertEqual(
                main(["--db", str(missing_db)], stdout=io.StringIO(), stderr=io.StringIO()),
                EXIT_USAGE_ERROR,
            )
            self.assertEqual(
                main(["--db", str(root)], stdout=io.StringIO(), stderr=io.StringIO()),
                EXIT_USAGE_ERROR,
            )

            proc_missing = subprocess.run(
                [sys.executable, str(AUDIT_SCRIPT_PATH), "--db", str(missing_db)],
                cwd=str(CHATROBOT_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_missing.returncode, EXIT_USAGE_ERROR)

            # 3. 损坏的非 SQLite 文件或缺少 messages 表的空库 -> 退出码 1
            corrupted_file = root / "corrupted.db"
            corrupted_file.write_bytes(b"NOT_A_VALID_SQLITE_HEADER_12345")
            self.assertEqual(
                main(
                    ["--db", str(corrupted_file), "--json"],
                    stdout=io.StringIO(),
                    stderr=io.StringIO(),
                ),
                EXIT_AUDIT_ERROR,
            )

            empty_sqlite = root / "empty.db"
            conn = sqlite3.connect(str(empty_sqlite))
            conn.execute("CREATE TABLE unrelated (id INTEGER PRIMARY KEY)")
            conn.commit()
            conn.close()
            self.assertEqual(
                main(
                    ["--db", str(empty_sqlite)],
                    stdout=io.StringIO(),
                    stderr=io.StringIO(),
                ),
                EXIT_AUDIT_ERROR,
            )


if __name__ == "__main__":
    unittest.main()
