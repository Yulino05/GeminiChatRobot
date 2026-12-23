"""及其猫本地测试工具（无需登录 QQ 即可测试各模块与完整链路）。

用法（在 ChatRobot 目录下运行）：
  1. 离线单元测试（无需 API Key、无需 NapCat）：
     python src/test_local.py unit

  2. 终端模拟群聊（需在 .env 配置 GEMINI_API_KEY，可测人设、本地图片/GIF 识别、/总结）：
     python src/test_local.py chat

  3. 启动本地假 NapCat 服务器（配合另一个终端运行 python src/main.py 做端到端联调）：
     python src/test_local.py mock-napcat [group_id]
"""

from __future__ import annotations

import asyncio
import io
import json
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from PIL import Image

from actions import RepeatDetector
from adapters import (
    IncomingMessage,
    NapCatAdapter,
    PlatformAdapter,
    parse_group_message_event,
    parse_private_message_event,
)
from core.brain import BotBrain
from core.config import BASE_DIR, settings
from core.memory import MemoryStore
from core.tools import (
    CatchphraseManager,
    DynamicInterjectionTracker,
    GroupCooldown,
    MemeManager,
    MessageDebouncer,
    PreparedImage,
    StickerManager,
    _process_image_sync,
    clean_human_bubble_text,
    encode_file_to_base64,
    extract_command_text,
    extract_sticker_tag,
    is_pass_reply,
    resolve_reply_length_profile,
    should_trigger_reply,
    split_human_bubbles,
)


# === 1. 离线单元测试（零外部依赖、不消耗 API 额度） ===
def run_unit_tests() -> None:
    print("=== [1/12] 测试 MemoryStore (SQLite 建表与读写) ===")
    with tempfile.TemporaryDirectory() as tmpdir:
        db_file = Path(tmpdir) / "test_memory.db"
        store = MemoryStore(db_file)
        try:
            row1 = store.save_message(
                group_id=100001,
                message_id=501,
                user_id=20001,
                nickname="卡丘",
                role="user",
                content="今天晚上打游戏吗 [图片/表情包]",
                image_urls=["https://example.com/meme.gif"],
            )
            store.update_image_caption(row1, "一只猫猫举牌写着求带飞")
            store.save_message(
                group_id=100001,
                message_id=502,
                user_id=99999,
                nickname="及其喵",
                role="assistant",
                content="带我一个喵！",
            )
            recent = store.get_recent_messages(100001, limit=10)
            assert len(recent) == 2, f"期望 2 条记录，实际 {len(recent)}"
            assert recent[0].image_caption == "一只猫猫举牌写着求带飞"

            by_id = store.get_message_by_onebot_id(100001, 501)
            assert by_id is not None and by_id.nickname == "卡丘"

            store.upsert_user_profile(100001, 20001, "卡丘", "经常熬夜打游戏")
            store.upsert_user_profile(100001, 20002, "小明", None)
            store.update_user_traits(100001, 20001, "嘴硬心软、SC打捞党", nickname="卡丘")
            profiles = store.get_group_profiles(100001)
            assert len(profiles) == 1 and profiles[0].memo == "经常熬夜打游戏" and "SC打捞党" in profiles[0].traits
            single = store.get_user_profile(100001, 20001)
            assert single is not None and single.nickname == "卡丘" and single.memo == "经常熬夜打游戏"
            # 确认按在场成员查询与不跨群共享
            assert len(store.get_profiles_for_users(100001, [20001])) == 1
            assert store.get_user_profile(100002, 20001) is None
            assert store.get_known_nicknames(100001, [20001, 99999]) == {20001: "卡丘"}
            assert store.get_known_nicknames(100002, [20001]) == {}

            # 验证轻量群友关系存储（双向去重 + 按群隔离）
            store.upsert_relation(100001, 20002, 20001, "一起打捞翻车的搭档")
            rels = store.get_relations_for_users(100001, [20001])
            assert len(rels) == 1 and rels[0].nick_a == "卡丘" and rels[0].nick_b == "小明"
            assert store.get_relations_for_users(100002, [20001]) == []
            assert store.delete_relation(100001, 20001, 20002) is True
            assert store.get_group_relations(100001) == []

            assert store.delete_user_profile_memo(100001, 20001) is True
            assert store.get_group_profiles(100001) == []

            # 验证图片 SHA256 哈希缓存
            assert store.get_image_caption_cache("abc123") is None
            store.save_image_caption_cache("abc123", "猫猫举牌求带飞")
            assert store.get_image_caption_cache("abc123") == "猫猫举牌求带飞"
            assert store.count_image_cache() == 1

            store.save_summary(100001, recent[0].created_at, recent[-1].created_at, "测试总结")

            # 验证过期上下文过滤（3 天前的旧消息不混入 24h 日常上下文，但 /总结 仍可读到）
            old_ts = int(time.time()) - 72 * 3600
            store.save_message(
                group_id=100001,
                message_id=500,
                user_id=20001,
                nickname="卡丘",
                role="user",
                content="三天前的旧消息",
                created_at=old_ts,
            )
            assert len(store.get_recent_messages(100001, limit=10, max_age_seconds=24 * 3600)) == 2
            assert len(store.get_recent_messages(100001, limit=10)) == 3

            # 验证昵称未变时不无意义刷新 updated_at
            before_ts = store.get_user_profile(100001, 20002).updated_at
            time.sleep(0.02)
            store.upsert_user_profile(100001, 20002, "小明", memo=None)
            assert store.get_user_profile(100001, 20002).updated_at == before_ts

            # 验证成长水位线（只查新消息、重启不丢、清空时归零）
            assert store.get_last_growth_msg_id(100001) == 0
            assert store.count_user_messages_after(100001, 0) == 2
            store.set_last_growth_msg_id(100001, row1)
            assert store.get_last_growth_msg_id(100001) == row1
            after_rows = store.get_messages_after_id(100001, row1)
            assert len(after_rows) == 2 and all(m.id > row1 for m in after_rows)

            assert store.count_session_messages(100001) == 3
            assert store.clear_session_messages(100001) == 3
            assert store.count_session_messages(100001) == 0
            assert store.get_last_growth_msg_id(100001) == 0
        finally:
            store.close()
    print("  PASS: MemoryStore 读写、哈希缓存、过期过滤、水位线与群友档案正常")

    print("=== [2/12] 测试 OneBot v11 消息解析 (Array 与 CQ 码) ===")
    array_event = {
        "group_id": 100001,
        "user_id": 20001,
        "self_id": 99999,
        "message_id": 601,
        "sender": {"card": "卡丘大王", "nickname": "卡丘"},
        "message": [
            {"type": "reply", "data": {"id": "501"}},
            {"type": "at", "data": {"qq": "99999"}},
            {"type": "text", "data": {"text": " 锐评一下这张图"}},
            {"type": "image", "data": {"url": "https://example.com/a.png", "summary": "[动画表情]"}},
            {"type": "mface", "data": {"url": "https://example.com/b.gif", "summary": "[猫猫震惊]"}},
        ],
    }
    parsed = parse_group_message_event(array_event)
    assert parsed.is_at_bot is True
    assert parsed.reply_message_id == 501
    assert parsed.nickname == "卡丘大王"
    assert parsed.text == "锐评一下这张图"
    assert len(parsed.image_urls) == 2

    cq_event = {
        "group_id": 100001,
        "user_id": 20002,
        "self_id": 99999,
        "message_id": 602,
        "sender": {"nickname": "小sc"},
        "message": "[CQ:at,qq=99999] 糖糖在吗 [CQ:image,url=https://example.com/c.jpg]",
    }
    parsed_cq = parse_group_message_event(cq_event)
    assert parsed_cq.is_at_bot is True
    assert parsed_cq.image_urls == ["https://example.com/c.jpg"]

    private_event = {
        "user_id": 10000001,
        "self_id": 99999,
        "message_id": 701,
        "sender": {"remark": "主人", "nickname": "测试号"},
        "message": [{"type": "text", "data": {"text": "私聊测试一下"}}],
    }
    parsed_priv = parse_private_message_event(private_event)
    assert parsed_priv.session_id == -10000001
    assert parsed_priv.nickname == "主人"
    assert parsed_priv.text == "私聊测试一下"
    print("  PASS: OneBot 群聊/私聊消息段与 CQ 码解析正常")

    print("=== [3/12] 测试图片透明底处理与 GIF 动图抽帧拼接 ===")
    # 1) 透明 PNG
    png_buf = io.BytesIO()
    Image.new("RGBA", (300, 300), (255, 100, 100, 128)).save(png_buf, format="PNG")
    out_png = _process_image_sync(png_buf.getvalue())
    with Image.open(io.BytesIO(out_png)) as result_img:
        assert result_img.format == "JPEG" and result_img.mode == "RGB"

    # 2) 5 帧动态 GIF（应抽取 3 帧横向拼接，宽度变为 3 倍）
    gif_frames = [
        Image.new("RGB", (100, 80), color)
        for color in [(255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 0), (0, 255, 255)]
    ]
    gif_buf = io.BytesIO()
    gif_frames[0].save(
        gif_buf,
        format="GIF",
        save_all=True,
        append_images=gif_frames[1:],
        duration=100,
        loop=0,
    )
    out_gif = _process_image_sync(gif_buf.getvalue())
    with Image.open(io.BytesIO(out_gif)) as stitched:
        assert stitched.format == "JPEG"
        assert stitched.width == 300 and stitched.height == 80, (
            f"期望拼接尺寸 300x80，实际 {stitched.size}"
        )
    print("  PASS: 静态图转码与动图 3 帧拼接正常")

    print("=== [4/12] 测试触发判断与冷却控制 ===")
    cd = GroupCooldown(normal_seconds=10.0, at_seconds=1.0, per_group_seconds={100001: 0.0, 100002: 30.0})
    trigger, is_direct = should_trigger_reply(parsed, ["及其喵", "糖糖"], 0.0, cd)
    assert trigger is True and is_direct is True
    cd.mark_replied(100001)
    trigger_again, _ = should_trigger_reply(parsed, ["及其喵", "糖糖"], 0.0, cd)
    assert trigger_again is False, "冷却期内不应重复触发"
    assert cd.remaining_seconds(100001, is_direct=True) > 0.0
    assert cd.remaining_seconds(100001, is_direct=False) == 0.0
    # 验证分群非 @ 冷却：100001 设为 0s 可立即插话，100002 设为 30s 被拦截
    cd.mark_replied(100002)
    assert cd.can_reply(100001, is_direct=False) is True
    assert cd.can_reply(100002, is_direct=False) is False
    # 验证场景自适应字数档位（无详细解答，全程保持群聊简短风格）
    p_ambient = resolve_reply_length_profile(verbosity="auto", text="哈哈哈哈", is_direct=False)
    p_short = resolve_reply_length_profile(verbosity="auto", text="晚上吃啥", is_direct=True)
    p_casual = resolve_reply_length_profile(verbosity="auto", text="为什么这个副本老是翻车，怎么打？", is_direct=True)
    p_short_override = resolve_reply_length_profile(verbosity="short", text="为什么这个副本老是翻车，怎么打？", is_direct=True)
    assert p_ambient.mode == "ambient"
    assert p_short.mode == "short"
    assert p_casual.mode == "casual"
    assert p_short_override.mode == "short"

    # 验证带前置提示词的指令解析（如 暮暮/帮助、暮暮 /总结 今天）
    assert extract_command_text("暮暮/帮助", "暮暮") == "/帮助"
    assert extract_command_text("暮暮 /总结 今天", "暮暮") == "/总结 今天"
    assert extract_command_text("暮暮 晚上吃啥", "暮暮") is None
    assert extract_command_text("/帮助", "暮暮", allow_bare=False) is None
    assert extract_command_text("/帮助", "暮暮", allow_bare=True) == "/帮助"

    # 验证动态插话热度：平时降频、主人发言提频、连续发言提频、超上限自动降温
    tracker = DynamicInterjectionTracker()
    p_idle, _, mode_idle = tracker.compute_effective_probability(
        group_id=100001, base_probability=0.10, is_owner=False
    )
    assert abs(p_idle - 0.05) < 1e-6 and mode_idle == "平时降频"

    p_owner, _, mode_owner = tracker.compute_effective_probability(
        group_id=100001, base_probability=0.10, is_owner=True
    )
    assert abs(p_owner - 0.25) < 1e-6 and mode_owner == "主人提频"

    tracker.record_bot_reply(100001, is_direct=False, active_window=90.0)
    assert tracker.is_in_active_window(100001, active_window=90.0) is True
    assert tracker.is_in_active_window(999999, active_window=90.0) is False

    # 验证「引用回复机器人」即使没 @ 也没叫名字也视为直呼追问
    plain_msg = parse_group_message_event(
        {
            "post_type": "message",
            "message_type": "group",
            "group_id": 100001,
            "user_id": 20002,
            "self_id": 99999,
            "message_id": 701,
            "sender": {"nickname": "群友甲"},
            "message": [{"type": "text", "data": {"text": "那然后呢"}}],
        }
    )
    trig_reply_bot, direct_reply_bot = should_trigger_reply(
        parsed=plain_msg,
        bot_aliases=["及其喵"],
        random_probability=0.0,
        cooldown=GroupCooldown(normal_seconds=30.0, at_seconds=0.0),
        is_reply_to_bot=True,
    )
    assert trig_reply_bot is True and direct_reply_bot is True

    p_streak, _, mode_streak = tracker.compute_effective_probability(
        group_id=100001, base_probability=0.10, is_owner=False, max_ambient_streak=2
    )
    assert abs(p_streak - 0.20) < 1e-6 and mode_streak == "连聊提频"

    tracker.record_bot_reply(100001, is_direct=False, active_window=90.0)
    p_cool, _, mode_cool = tracker.compute_effective_probability(
        group_id=100001, base_probability=0.10, is_owner=False, max_ambient_streak=2
    )
    assert abs(p_cool - 0.05) < 1e-6 and mode_cool == "连聊降温"

    # 验证拟人分段气泡、句尾句号清理、[PASS] 自主跳过与 +1 复读队形检测
    assert clean_human_bubble_text("真的假的啊。") == "真的假的啊"
    assert clean_human_bubble_text("好耶……") == "好耶……"
    assert clean_human_bubble_text("为什么呀？") == "为什么呀？"
    assert split_human_bubbles("草 真的假的。\n刚上船就炸了啊。\n这也太倒霉了吧~", max_bubbles=3) == [
        "草 真的假的",
        "刚上船就炸了啊",
        "这也太倒霉了吧~",
    ]
    assert len(split_human_bubbles("第一句。\n第二句。\n第三句。\n第四句。", max_bubbles=2)) == 2
    structured_guide = "1. 先去奥里森买配装。\n2. 再飞去微科拉货。"
    assert split_human_bubbles(structured_guide, max_bubbles=3) == [structured_guide]

    assert is_pass_reply("[PASS]") is True
    assert is_pass_reply(" 【pass】 ") is True
    assert is_pass_reply("PASS。") is True
    assert is_pass_reply("这把可以直接 pass 掉啦") is False

    rep = RepeatDetector()
    assert rep.observe_and_should_repeat(group_id=100001, user_id=1, text="草", probability=1.0) is None
    assert rep.observe_and_should_repeat(group_id=100001, user_id=1, text="草", probability=1.0) is None, "同一人连发不应触发+1"
    assert rep.observe_and_should_repeat(group_id=100001, user_id=2, text="草", probability=1.0) == "草"
    # 刚刚复读过的同一句在冷却期内不重复复读
    assert rep.observe_and_should_repeat(group_id=100001, user_id=3, text="草", probability=1.0) is None
    assert rep.observe_and_should_repeat(group_id=100001, user_id=4, text="草", probability=1.0) is None
    assert rep.observe_and_should_repeat(group_id=100001, user_id=5, text="[图片/表情包]", probability=1.0) is None
    print("  PASS: 触发判断、分群冷却、动态插话、分段连发、[PASS]与+1复读正常")

    print("=== [5/12] 测试 .env 配置热重载与容错保护 ===")
    from core.config import Settings

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_env = Path(tmpdir) / ".env"
        tmp_env.write_text(
            "BOT_NAME=及其喵\nALLOWED_GROUPS=111\nRANDOM_REPLY_PROBABILITY=0.05\nCONTEXT_LIMIT=20\n",
            encoding="utf-8",
        )
        cfg = Settings(env_path=tmp_env)
        assert cfg.allowed_groups == {111}
        assert cfg.context_limit == 20
        assert cfg.reload_if_changed() is False

        # 模拟修改 .env（包含一个故意写错的非法数字，验证容错 + 分群概率 + 分群冷却）
        time.sleep(0.05)
        tmp_env.write_text(
            "BOT_NAME=新糖糖\nALLOWED_GROUPS=111,222\nALLOWED_PRIVATE_USERS=888，999\nRANDOM_REPLY_PROBABILITY=0.15\n"
            "GROUP_REPLY_PROBABILITIES=111：0.02，222:0\nGROUP_COOLDOWN_SECONDS=10\n"
            "DIRECT_COOLDOWN_SECONDS=3.5\nREPLY_DELAY_SECONDS=1.5~4.0\n"
            "GROUP_COOLDOWNS=111：3，222:30\nCONTEXT_LIMIT=abc\nAUTO_CAPTION_IMAGES=true\n",
            encoding="utf-8",
        )
        assert cfg.reload_if_changed() is True
        assert cfg.bot_name == "新糖糖"
        assert cfg.allowed_groups == {111, 222}
        assert cfg.allowed_private_users == {888, 999}
        assert cfg.at_cooldown_seconds == 3.5
        assert cfg.reply_delay_range == (1.5, 4.0)
        assert abs(cfg.random_reply_probability - 0.15) < 1e-6
        assert abs(cfg.get_reply_probability(111) - 0.02) < 1e-6
        assert cfg.get_reply_probability(222) == 0.0
        assert abs(cfg.get_reply_probability(333) - 0.15) < 1e-6
        assert cfg.get_group_cooldown(111) == 3.0
        assert cfg.get_group_cooldown(222) == 30.0
        assert cfg.get_group_cooldown(333) == 10.0
        assert cfg.context_limit == 20, "非法数字应保留旧值不崩溃"
        assert cfg.auto_caption_images is True
        assert cfg.reload_if_changed() is False
    print("  PASS: .env 热重载与格式容错正常")

    print("=== [6/12] 测试本地表情包扫描、标签解析与 Base64 编码 ===")
    with tempfile.TemporaryDirectory() as tmpdir:
        s_dir = Path(tmpdir) / "emojy"
        (s_dir / "开心").mkdir(parents=True)
        (s_dir / "空目录").mkdir(parents=True)
        img_a = s_dir / "开心" / "happy1.png"
        img_b = s_dir / "开心" / "happy2.png"
        img_flat = s_dir / "26_软萌委屈_🥺.png"
        img_24 = s_dir / "24_气到消音_🤬.png"
        Image.new("RGB", (64, 64), (255, 200, 0)).save(img_a, format="PNG")
        Image.new("RGB", (64, 64), (0, 200, 255)).save(img_b, format="PNG")
        Image.new("RGB", (64, 64), (255, 180, 200)).save(img_flat, format="PNG")
        Image.new("RGB", (64, 64), (255, 80, 80)).save(img_24, format="PNG")

        mgr = StickerManager(s_dir)
        cats = mgr.list_available_categories()
        assert set(cats) == {"开心", "软萌委屈", "气到消音"}, f"期望扫描目录与平铺文件，实际 {cats}"
        assert mgr.pick_sticker("24") == img_24, "应支持直接按编号 24 定位表情包"
        assert mgr.pick_sticker("26") == img_flat

        clean, chosen = extract_sticker_tag("好耶一起去玩喵！ [表情:开心]", cats, sticker_manager=mgr)
        assert clean == "好耶一起去玩喵！" and chosen == "开心"

        # 验证纯表情包回复（正文为空，只发一张贴切表情包）
        clean_only, chosen_only = extract_sticker_tag("[表情:开心]", cats, sticker_manager=mgr)
        assert clean_only == "" and chosen_only == "开心"

        # 验证平铺表情包支持主标签、完整文件名、以及模型模仿出的 [发了表情包:xxx] / 裸 [表情包] 变体
        clean_flat, chosen_flat = extract_sticker_tag("呜呜 [表情:26_软萌委屈_🥺]", cats, sticker_manager=mgr)
        assert clean_flat == "呜呜" and chosen_flat == "软萌委屈"
        assert mgr.pick_sticker("软萌委屈") == img_flat

        clean_mimic, chosen_mimic = extract_sticker_tag("哼才不是呢 [发了表情包:软萌委屈]", cats, sticker_manager=mgr)
        assert clean_mimic == "哼才不是呢" and chosen_mimic == "软萌委屈"

        clean_bare, chosen_bare = extract_sticker_tag("看我卖萌 [表情包] ✨", [], sticker_manager=mgr)
        assert clean_bare == "看我卖萌  ✨" and chosen_bare is None

        clean_bad, chosen_bad = extract_sticker_tag("哼哼 [表情:不存在的情绪]", cats, sticker_manager=mgr)
        assert clean_bad == "哼哼" and chosen_bad is None

        first_pick = mgr.pick_sticker("开心")
        second_pick = mgr.pick_sticker("开心")
        assert first_pick is not None and second_pick is not None and first_pick != second_pick
        b64 = encode_file_to_base64(first_pick)
        assert len(b64) > 20

        # 验证按会话冷却最近刚用过的表情包标签
        mgr.mark_used(100001, "软萌委屈")
        cooled = mgr.get_shuffled_candidates(100001)
        assert set(cooled) == {"开心", "气到消音"}, f"期望排除刚用过的软萌委屈，实际 {cooled}"
        # 其他会话互不影响
        other_session = mgr.get_shuffled_candidates(100002)
        assert set(other_session) == {"开心", "软萌委屈", "气到消音"}

        # 验证二次元口癖抽签与防复读
        cp_file = Path(tmpdir) / "catchphrases.txt"
        cp_file.write_text("# 注释\n星光收到~ | 答应帮忙时\n双子雷达滴滴响\n", encoding="utf-8")
        cp_mgr = CatchphraseManager(cp_file, recent_cooldown=1)
        assert len(cp_mgr.load_entries()) == 2
        assert cp_mgr.roll_catchphrase(100001, 0.0) is None
        c1 = cp_mgr.roll_catchphrase(100001, 1.0)
        c2 = cp_mgr.roll_catchphrase(100001, 1.0)
        assert c1 is not None and c2 is not None and c1.phrase != c2.phrase

        # 验证热梗/谐音词典按需命中与自动触发（如 及其及其 -> Gemini）
        meme_file = Path(tmpdir) / "memes.txt"
        meme_file.write_text(
            "及其及其,及其米 | 指的是 Google Gemini 谐音梗 | 触发\n"
            "30k | 星际公民经典断线报错 | 静默\n",
            encoding="utf-8",
        )
        meme_mgr = MemeManager(meme_file)
        hits1, trig1 = meme_mgr.match_text("今天这个及其及其太强了")
        assert trig1 is True and len(hits1) == 1 and "Gemini" in hits1[0].meaning
        hits2, trig2 = meme_mgr.match_text("刚刚又遇到 30K 断线了")
        assert trig2 is False and len(hits2) == 1 and hits2[0].matched_keyword == "30k"
        hits3, trig3 = meme_mgr.match_text("今晚吃火锅吗")
        assert trig3 is False and hits3 == []
    print("  PASS: 表情包、二次元口癖与热梗词典按需命中正常")

    print("=== [7/12] 测试连发消息合并 (MessageDebouncer) ===")

    async def _test_debouncer() -> None:
        flushed: list[tuple[int, list[str]]] = []

        async def _on_flush(sid: int, batch: list[str]) -> None:
            flushed.append((sid, list(batch)))

        debouncer: MessageDebouncer[str] = MessageDebouncer(
            on_flush=_on_flush,
            get_delay=lambda: 0.12,
            max_items=4,
        )
        # 连续发 3 条应合并为 1 批
        debouncer.push(1001, "暮暮")
        await asyncio.sleep(0.04)
        debouncer.push(1001, "问你个事")
        await asyncio.sleep(0.04)
        debouncer.push(1001, "晚上吃啥")
        assert debouncer.has_pending(1001) is True
        assert debouncer.peek_items(1001) == ["暮暮", "问你个事", "晚上吃啥"]
        await asyncio.sleep(0.22)
        assert flushed == [(1001, ["暮暮", "问你个事", "晚上吃啥"])], f"实际 {flushed}"

        # 达到 max_items=4 时应立即合并输出
        for i in range(4):
            debouncer.push(1002, f"第{i+1}条")
        await asyncio.sleep(0.05)
        assert flushed[-1] == (1002, ["第1条", "第2条", "第3条", "第4条"])

        # 验证 clear_session（/清空上下文 或 /静音 时取消待发缓冲）
        debouncer.push(1003, "清空前的旧消息")
        assert debouncer.has_pending(1003) is True
        debouncer.clear_session(1003)
        assert debouncer.has_pending(1003) is False
        await asyncio.sleep(0.18)
        assert all(sid != 1003 for sid, _ in flushed)

        # 验证热聊追问 delay_override（即使默认窗口很长也能快速刷出）
        slow_debouncer: MessageDebouncer[str] = MessageDebouncer(
            on_flush=_on_flush,
            get_delay=lambda: 10.0,
            max_items=4,
        )
        slow_debouncer.push(1004, "追问一下", delay_override=0.05)
        await asyncio.sleep(0.15)
        assert flushed[-1] == (1004, ["追问一下"])
        await slow_debouncer.cancel_all()
        await debouncer.cancel_all()

    asyncio.run(_test_debouncer())
    print("  PASS: 连发消息窗口合并与上限立即触发正常")

    print("=== [8/12] 测试星际公民本地 RAG 知识库切分、增量索引与检索 ===")
    from core.knowledge import KnowledgeBase, chunk_document

    sample_md = (
        "# 星际公民打捞攻略\n\n"
        "## 秃鹫号 (Vulture) 卖货流程\n"
        "开 Vulture 打捞完 RMC 再生材料箱子后，可前往主城 TDD（贸易发展部）出售，单箱收益很稳定。\n\n"
        "## 常见 Bug 排查\n"
        "遇到电梯吞人或 30k 断线时，重启客户端后飞船通常会触发恢复保护，尽量不要急着直接理赔。\n"
    )
    chunks = chunk_document(sample_md, max_chars=120, overlap_chars=20)
    assert len(chunks) >= 2
    assert any("Vulture" in h for h, _ in chunks)

    async def _test_kb() -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            kb_dir = Path(tmpdir) / "knowledge"
            kb_dir.mkdir()
            (kb_dir / "sc_salvage.md").write_text(sample_md, encoding="utf-8")
            kb = KnowledgeBase(
                knowledge_dir=kb_dir,
                db_path=Path(tmpdir) / "Knowledge.db",
                embed_fn=None,  # 离线单元测试走关键词回退
            )
            try:
                stats1 = await kb.sync_index()
                assert stats1.total_files == 1 and stats1.updated_files == 1 and stats1.total_chunks >= 2
                # 二次同步未改动文件应跳过
                stats2 = await kb.sync_index()
                assert stats2.updated_files == 0
                hits = await kb.search("Vulture 秃鹫号 RMC 怎么卖货", top_k=2, min_score=0.2)
                assert hits and "TDD" in hits[0].content
            finally:
                kb.close()

    asyncio.run(_test_kb())
    print("  PASS: 星际公民知识库标题切分、增量索引与关键词检索正常")

    print("=== [9/12] 测试解耦互动工具层 (纯自然语言 Function Calling) 与拆分模块 ===")
    from actions import (
        AI_ACTION_TOOL_NAME,
        ActionContext,
        ActionRegistry,
        KeywordStickerAction,
        RepeatPlusOneAction,
    )
    from core.commands import CommandContext, CommandHandler
    from core.profile_growth import ProfileGrowthService
    from main import SingleInstanceLock

    assert CommandContext is not None and CommandHandler is not None and ProfileGrowthService is not None
    assert BotBrain is not None and NapCatAdapter is not None and PlatformAdapter is not None

    with tempfile.TemporaryDirectory() as lock_tmp:
        lk1 = SingleInstanceLock(Path(lock_tmp) / "bot.lock", Path(lock_tmp) / "bot.pid")
        lk2 = SingleInstanceLock(Path(lock_tmp) / "bot.lock", Path(lock_tmp) / "bot.pid")
        assert lk1.acquire() is True
        assert lk2.acquire() is False, "同一目录不应允许两个机器人实例同时获取单实例锁"
        lk1.release()
        assert lk2.acquire() is True, "释放后应可重新获取锁"
        lk2.release()

    async def _test_actions() -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            s_dir = Path(tmpdir) / "emojy"
            s_dir.mkdir()
            img_24 = s_dir / "24_气到消音_🤬.png"
            Image.new("RGB", (64, 64), (255, 60, 60)).save(img_24, format="PNG")

            kw_file = Path(tmpdir) / "keyword_stickers.txt"
            kw_file.write_text(
                "攻击,立即攻击 | 24 | 当群友让你攻击或教训某位群友时调用\n",
                encoding="utf-8",
            )

            db_file = Path(tmpdir) / "action_mem.db"
            mem = MemoryStore(db_file)
            mem.upsert_user_profile(group_id=100001, user_id=55555, nickname="夕小弟", memo="星际公民好友")
            assert mem.find_user_id_by_nickname(100001, "夕小弟") == 55555
            assert mem.find_user_id_by_nickname(100002, "夕小弟") is None, "昵称查QQ必须严格按群隔离"

            sticker_mgr = StickerManager(s_dir)
            registry = ActionRegistry()
            registry.register(KeywordStickerAction(rules_path=kw_file, stickers=sticker_mgr))
            registry.register(RepeatPlusOneAction())

            sent_texts: list[tuple[int, str]] = []
            sent_images: list[tuple[int, str, list[int]]] = []
            saved_replies: list[str] = []

            async def _fake_send_text(*, target_id: int, text: str, is_private: bool, reply_message_id: int | None = None) -> int:
                sent_texts.append((target_id, text))
                return 9001

            async def _fake_send_image(*, target_id: int, image_path: Path, is_private: bool, at_user_ids: Any = ()) -> int:
                sent_images.append((target_id, image_path.name, list(at_user_ids)))
                return 9002

            def _make_ctx(text: str, at_uids: list[int]) -> ActionContext:
                return ActionContext(
                    session_id=100001,
                    target_id=100001,
                    user_id=10000001,
                    self_id=99999,
                    text=text,
                    is_private=False,
                    at_user_ids=at_uids,
                    command_prefix="暮暮",
                    base_reply_probability=0.5,
                    repeat_plus_one_probability=0.0,
                    send_text=_fake_send_text,
                    send_image=_fake_send_image,
                    get_session_lock=lambda sid: asyncio.Lock(),
                    is_muted=lambda sid: False,
                    can_reply=lambda sid, d: True,
                    mark_cooldown=lambda sid: None,
                    record_reply_sent=lambda sid, d: None,
                    save_assistant_message=lambda sid, mid, uid, content: saved_replies.append(content),
                    resolve_nickname_to_qq=mem.find_user_id_by_nickname,
                )

            # 1) 本地分发不拦截自然语言点名（交由 Gemini Function Calling 理解触发）
            assert registry.dispatch(_make_ctx("暮暮攻击", [55555])) is False

            # 2) Function Calling 声明动态生成与执行（支持昵称转 QQ 与上下文 @ 兜底）
            decls = registry.get_ai_tool_declarations()
            assert len(decls) == 1 and decls[0].name == AI_ACTION_TOOL_NAME
            assert "攻击" in (decls[0].description or "")

            res = await registry.execute_ai_tool(
                AI_ACTION_TOOL_NAME,
                {"action_name": "攻击", "target_qq": "夕小弟", "comment": "接招吧喵~"},
                _make_ctx("暮暮帮我教训一下夕小弟", []),
            )
            assert res["ok"] is True
            assert res["target_at_uids"] == [55555]
            assert sent_texts[-1] == (100001, "接招吧喵~")
            assert sent_images[-1] == (100001, "24_气到消音_🤬.png", [55555])

            res_at_fallback = await registry.execute_ai_tool(
                AI_ACTION_TOOL_NAME,
                {"action_name": "攻击"},
                _make_ctx("暮暮攻击", [55555]),
            )
            assert res_at_fallback["ok"] is True and res_at_fallback["target_at_uids"] == [55555]
            mem.close()

    asyncio.run(_test_actions())

    # 验证「大脑 (BotBrain) + 自定义外设 (PlatformAdapter)」完全解耦可独立运行（模拟 B站/Discord 外设）
    async def _test_core_adapter_decoupling() -> None:
        with tempfile.TemporaryDirectory() as ad_tmp:
            ad_root = Path(ad_tmp)
            ad_env = ad_root / ".env"
            ad_env.write_text("BOT_NAME=及其猫\nCOMMAND_PREFIX=暮暮\n", encoding="utf-8")
            ad_cl = ad_root / "changelog.md"
            ad_cl.write_text("## v0.2.0 | 2026-12-24 | 大脑与外设解耦\n- 支持多平台外设接入\n", encoding="utf-8")
            ad_cfg = Settings(
                env_path=ad_env,
                db_path=ad_root / "Memory.db",
                knowledge_db_path=ad_root / "Knowledge.db",
                changelog_path=ad_cl,
            )
            brain = BotBrain(ad_cfg)
            sent_out: list[tuple[int, str, bool]] = []

            class _MockBilibiliAdapter(PlatformAdapter):
                platform_name = "bilibili"

                async def send_text(
                    self,
                    *,
                    target_id: int,
                    text: str,
                    is_private: bool,
                    reply_message_id: int | None = None,
                ) -> int | None:
                    sent_out.append((target_id, text, is_private))
                    return 777

                async def send_image(
                    self,
                    *,
                    target_id: int,
                    image_path: Path,
                    is_private: bool,
                    at_user_ids: Any = (),
                ) -> int | None:
                    return 778

                async def run_forever(self) -> None:
                    return None

            try:
                assert brain.http_client.headers.get("User-Agent") == "JiqimiaoBot/0.2.0"
                mock_adapter = _MockBilibiliAdapter()
                msg = IncomingMessage(
                    platform="bilibili",
                    session_id=90001,
                    target_id=90001,
                    user_id=50001,
                    self_id=99999,
                    message_id=1001,
                    nickname="B站观众",
                    text="暮暮 /更新日志",
                    display_content="暮暮 /更新日志",
                    is_private=False,
                    is_at_bot=True,
                )
                await brain.handle_incoming(msg, mock_adapter)
                assert len(sent_out) == 1
                assert sent_out[0][0] == 90001 and "v0.2.0" in sent_out[0][1]
            finally:
                await brain.shutdown()

    asyncio.run(_test_core_adapter_decoupling())
    print("  PASS: 大脑/外设解耦架构与纯自然语言互动工具层全部正常")

    print("=== [10/12] 测试应用层注意力机制 (上下文分层 + 关键词/话题注意力唤醒) ===")
    from core.context_attention import AttentionKeywordManager, ContextAttentionEngine, compute_context_budget
    from core.memory import StoredMessage

    now_ts = int(time.time())
    mock_history = [
        # 3 小时前无关闲聊（时间久远，应被丢弃）
        StoredMessage(1, 100001, 101, 30001, "路人甲", "user", "今天中午吃了盖浇饭", [], "", now_ts - 10800),
        # 25 分钟前设定类高信息句（含「狐桃」，应因话题重叠+高信息句被召回焦点）
        StoredMessage(2, 100001, 102, 30002, "啧喵", "user", "暮暮以后请叫我狐桃哦", [], "", now_ts - 1500),
        # 几条水群噪音（应被降权/丢弃）
        StoredMessage(3, 100001, 103, 30003, "路人乙", "user", "哈哈", [], "", now_ts - 600),
        StoredMessage(4, 100001, 104, 30004, "路人丙", "user", "草", [], "", now_ts - 580),
        StoredMessage(5, 100001, 105, 30003, "路人乙", "user", "666", [], "", now_ts - 560),
        # 2 分钟前旁线聊天（中注意力氛围背景）
        StoredMessage(6, 100001, 106, 30004, "路人丙", "user", "今晚谁打副本记得喊我一声", [], "", now_ts - 120),
        # 1 分钟前被引用消息（必须进入焦点）
        StoredMessage(7, 100001, 107, 99999, "及其猫", "assistant", "好哒狐桃，等下一起去派罗拉货喵", [], "", now_ts - 60),
        # 30 秒前同说话人跟进（必须进入焦点）
        StoredMessage(8, 100001, 108, 30002, "啧喵", "user", "那我先开秃鹫号去接你", [], "", now_ts - 30),
    ]

    # 验证动态预算：插话预算显著小于直呼复杂对话预算
    amb_f, amb_b = compute_context_budget(max_context_limit=25, is_direct=False, is_private=False, current_text="哈哈")
    dir_f, dir_b = compute_context_budget(
        max_context_limit=25, is_direct=True, is_private=False, current_text="暮暮还记得刚刚说的派罗拉货计划吗？", has_quote=True
    )
    assert (amb_f + amb_b) < (dir_f + dir_b), f"插话预算({amb_f+amb_b})应小于复杂直呼({dir_f+dir_b})"

    attn = ContextAttentionEngine()
    res_attn = attn.select(
        candidates=mock_history,
        current_user_ids={30002},
        quoted_message_ids={107},
        owner_user_ids={10000001},
        current_text="狐桃准备起飞啦，秃鹫号在哪停着？",
        is_direct=True,
        is_private=False,
        max_context_limit=8,
        now_ts=now_ts,
    )
    focus_ids = {m.id for m in res_attn.focus_messages}
    selected_ids = {m.id for m in res_attn.selected_messages}
    assert 7 in focus_ids, "被引用的机器人消息必须进入核心焦点"
    assert 8 in focus_ids, "同说话人最近消息必须进入核心焦点"
    assert 2 in focus_ids, "包含匹配话题「狐桃」的早期设定应被召回核心焦点"
    assert 1 not in selected_ids, "3 小时前的无关旧消息应被自动裁剪"
    assert res_attn.dropped_count >= 1
    formatted_attn = attn.format_for_prompt(res_attn, is_private=False)
    assert "【核心焦点上下文" in formatted_attn

    # 验证注意力关键词唤醒模式（水词抑制 / 兴趣词+提问唤醒 / 延续话头唤醒 / 连聊降温 / 短英文词边界保护）
    with tempfile.TemporaryDirectory() as kw_tmp:
        ak_file = Path(kw_tmp) / "attention_keywords.txt"
        ak_file.write_text("星际公民,SC,30k,派罗,秃鹫 | 0.42\nAI,烤鱼 | 0.30\n", encoding="utf-8")
        ak_mgr = AttentionKeywordManager(ak_file)
        rules = ak_mgr.load_rules()
        assert ak_mgr.count_keywords() == 7

        # 1) 纯水词被 0 Token 抑制
        r_noise = attn.evaluate_activation(
            text="哈哈",
            has_images=False,
            base_probability=0.10,
            dynamic_probability=0.05,
            dynamic_cooldown_scale=1.0,
            dynamic_mode="平时降频",
            is_owner=False,
            in_active_window=False,
            ambient_streak=0,
            max_ambient_streak=4,
            keyword_rules=rules,
        )
        assert r_noise.effective_probability <= 0.01 and r_noise.direct_wake is False

        # 2) 短英文词边界保护（mail 不误命中 AI，script 不误命中 SC）
        r_mail = attn.evaluate_activation(
            text="check my mail script",
            has_images=False,
            base_probability=0.10,
            dynamic_probability=0.05,
            dynamic_cooldown_scale=1.0,
            dynamic_mode="平时降频",
            is_owner=False,
            in_active_window=False,
            ambient_streak=0,
            max_ambient_streak=4,
            keyword_rules=rules,
        )
        assert r_mail.matched_keywords == []

        # 3) 高兴趣关键词 + 提问 → 高注意力软激活
        r_sc = attn.evaluate_activation(
            text="星际公民 30k 以后秃鹫号怎么找回？",
            has_images=False,
            base_probability=0.10,
            dynamic_probability=0.05,
            dynamic_cooldown_scale=1.0,
            dynamic_mode="平时降频",
            is_owner=False,
            in_active_window=False,
            ambient_streak=0,
            max_ambient_streak=4,
            keyword_rules=rules,
        )
        assert r_sc.direct_wake is True and r_sc.effective_probability >= 0.65

        # 4) 紧接机器人话头延续 → 无需 @ 也能高概率自然接话
        r_cont = attn.evaluate_activation(
            text="派罗那边海盗多不多？",
            has_images=False,
            base_probability=0.10,
            dynamic_probability=0.20,
            dynamic_cooldown_scale=0.4,
            dynamic_mode="连聊提频",
            is_owner=False,
            in_active_window=True,
            ambient_streak=1,
            max_ambient_streak=4,
            keyword_rules=rules,
            recent_bot_texts=["那我们去派罗拉货喵"],
        )
        assert r_cont.direct_wake is True and "延续话头" in r_cont.reasons

        # 4b) 刚回复过的同一位群友紧接着追问（未 @ 也没中兴趣词），应高概率自动接住
        r_same_user = attn.evaluate_activation(
            text="那加上半个奢华罐头",
            has_images=False,
            base_probability=0.10,
            dynamic_probability=0.20,
            dynamic_cooldown_scale=0.4,
            dynamic_mode="连聊提频",
            is_owner=False,
            in_active_window=True,
            ambient_streak=0,
            max_ambient_streak=4,
            keyword_rules=rules,
            recent_bot_texts=["才1.1条就想拐走本喵呀？\n哼，至少得加个豪华罐头才考虑喵~"],
            is_replied_user=True,
            seconds_since_bot_reply=18.0,
        )
        assert r_same_user.direct_wake is True and r_same_user.effective_probability >= 0.90
        assert "同人追问" in r_same_user.reasons

        # 5) 连聊达上限自动降温 & 0.0 关闭群保持静默
        r_cool = attn.evaluate_activation(
            text="星际公民 30k 以后秃鹫号怎么找回？",
            has_images=False,
            base_probability=0.10,
            dynamic_probability=0.05,
            dynamic_cooldown_scale=1.0,
            dynamic_mode="连聊降温",
            is_owner=False,
            in_active_window=True,
            ambient_streak=4,
            max_ambient_streak=4,
            keyword_rules=rules,
        )
        assert r_cool.direct_wake is False and r_cool.effective_probability < 0.25

        r_off = attn.evaluate_activation(
            text="星际公民 30k",
            has_images=False,
            base_probability=0.0,
            dynamic_probability=0.0,
            dynamic_cooldown_scale=1.0,
            dynamic_mode="关闭",
            is_owner=True,
            in_active_window=True,
            ambient_streak=0,
            max_ambient_streak=4,
            keyword_rules=rules,
        )
        assert r_off.effective_probability == 0.0

    print("  PASS: 应用层上下文分层与关键词/话题注意力唤醒全部正常")

    print("=== [11/12] 测试主人全局深层记忆 (私聊提炼 + 隐私隔离 + 跨群纪念日高亮) ===")
    from datetime import datetime
    from core.owner_memory import OwnerMemoryService, extract_mmdd_from_text, infer_owner_memory_category

    bday_ts = int(datetime(2026, 12, 23, 12, 0, 0).timestamp())
    normal_ts = int(datetime(2026, 12, 25, 12, 0, 0).timestamp())
    assert extract_mmdd_from_text("今天是我生日", now_ts=bday_ts) == "12-23"
    assert extract_mmdd_from_text("12月23日是我的生日", now_ts=normal_ts) == "12-23"
    assert extract_mmdd_from_text("明天是纪念日", now_ts=bday_ts) == "12-24"
    assert infer_owner_memory_category("今天是我生日", event_mmdd="12-23") == "纪念日"

    async def _test_owner_memory() -> None:
        with tempfile.TemporaryDirectory() as om_tmp:
            om_db = Path(om_tmp) / "owner_mem.db"
            om_env = Path(om_tmp) / ".env"
            om_env.write_text("OWNER_QQ=10000001\nENABLE_OWNER_MEMORY=true\nOWNER_MEMORY_SYNC_INTERVAL=4\n", encoding="utf-8")
            om_cfg = Settings(env_path=om_env)
            om_store = MemoryStore(om_db)

            class _StubLLM:
                async def extract_owner_memories(self, **kwargs: Any) -> list[dict[str, Any]]:
                    return [
                        {
                            "category": "纪念日",
                            "content": "12月23日是主人的生日",
                            "share_in_group": True,
                            "event_mmdd": "12-23",
                            "ttl_days": None,
                        },
                        {
                            "category": "近况",
                            "content": "主人私下吐槽今天加班很累",
                            "share_in_group": False,
                            "event_mmdd": "",
                            "ttl_days": 5,
                        },
                    ]

            om_svc = OwnerMemoryService(
                cfg=om_cfg,
                memory=om_store,
                llm=_StubLLM(),  # type: ignore[arg-type]
                spawn_task=lambda coro: asyncio.create_task(coro),
            )
            try:
                # 1) 主人私聊写入消息并触发提炼同步
                priv_sid = -10000001
                r1 = om_store.save_message(
                    group_id=priv_sid,
                    message_id=801,
                    user_id=10000001,
                    nickname="测试主人",
                    role="user",
                    content="今天是我生日，不过别在群里说我加班很累",
                )
                saved, scanned = await om_svc.sync_from_private(priv_sid, 10000001, manual=False)
                assert saved == 2 and scanned == 1
                assert om_store.get_last_owner_mem_msg_id(priv_sid) == r1

                # 2) 验证群聊严格过滤私密条目，且过期条目自动隐藏
                expired_id = om_store.upsert_owner_memory(
                    owner_id=10000001,
                    category="近况",
                    content="上周感冒了",
                    share_in_group=True,
                    expires_at=bday_ts - 3600,
                )
                assert expired_id > 0
                group_mems = om_store.get_owner_memories([10000001], for_group=True, now_ts=bday_ts)
                priv_mems = om_store.get_owner_memories([10000001], for_group=False, now_ts=bday_ts)
                assert len(group_mems) == 1 and "生日" in group_mems[0].content
                assert len(priv_mems) == 2

                # 3) 生日当天即使主人暂未发言，也跨群高亮注入生日，且绝不泄露私密内容
                ctx_bday = om_svc.build_prompt_context(
                    [10000001],
                    is_private=False,
                    owner_present=False,
                    current_text="大家早上好",
                    now_ts=bday_ts,
                )
                assert "★今天正好是这一天！" in ctx_bday
                assert "加班很累" not in ctx_bday

                # 4) 非生日当天且群里未出现/未提及主人 → 不注入（省 Token）
                ctx_unrelated = om_svc.build_prompt_context(
                    [10000001],
                    is_private=False,
                    owner_present=False,
                    current_text="今晚去派罗拉货吗",
                    owner_nicknames=["测试主人"],
                    now_ts=normal_ts,
                )
                assert ctx_unrelated == ""

                # 5) 主人在场或私聊场景 → 正常注入（私聊含仅私聊标签）
                ctx_owner_in_group = om_svc.build_prompt_context(
                    [10000001],
                    is_private=False,
                    owner_present=True,
                    current_text="我上线了",
                    now_ts=normal_ts,
                )
                assert "12月23日是主人的生日" in ctx_owner_in_group and "加班很累" not in ctx_owner_in_group

                ctx_private = om_svc.build_prompt_context(
                    [10000001],
                    is_private=True,
                    owner_present=True,
                    current_text="在干嘛",
                    now_ts=normal_ts,
                )
                assert "加班很累" in ctx_private and "仅私聊/勿外传" in ctx_private

                # 6) 按关键词删除记忆
                assert om_store.delete_owner_memory([10000001], "加班") == 1
                assert om_store.count_owner_memories([10000001], now_ts=bday_ts) == 1
            finally:
                om_store.close()

    asyncio.run(_test_owner_memory())
    print("  PASS: 主人全局深层记忆提炼、隐私分级与跨群纪念日高亮全部正常")

    print("=== [12/12] 测试版本更新日志感知工具 (热读取 + 自动递增版本 + 动态版本号 + 意图识别) ===")
    import core
    from core.changelog_tool import ChangelogManager, bump_patch_version, get_current_version

    assert bump_patch_version("v0.1.6") == "v0.1.7"
    assert bump_patch_version("") == "v0.1.1"
    # 验证项目包级版本号动态同步自当前 prompts/changelog.md
    live_ver = get_current_version()
    assert core.__version__ == live_ver and live_ver != "0.0.0"

    with tempfile.TemporaryDirectory() as cl_tmp:
        cl_file = Path(cl_tmp) / "changelog.md"
        cl_mgr = ChangelogManager(cl_file)
        assert cl_mgr.get_current_version() == "0.0.0"

        e1 = cl_mgr.append_entry(
            title="主人深层记忆",
            items=["支持从私聊提炼生日并跨群同步"],
            version="v0.1.5",
            date_str="2026-12-23",
        )
        assert e1.version == "v0.1.5"
        assert cl_mgr.get_current_version() == "0.1.5"
        assert cl_mgr.get_current_version(strip_v=False) == "v0.1.5"
        e2 = cl_mgr.append_entry(
            title="版本更新感知工具",
            items=["自然语言问更新内容自动回答", "新增 /更新日志 与 /记更新"],
            date_str="2026-12-23",
        )
        assert e2.version == "v0.1.6"
        assert cl_mgr.get_current_version() == "0.1.6"
        assert get_current_version(cl_file) == "0.1.6"
        assert get_current_version(cl_file, strip_v=False) == "v0.1.6"

        loaded = cl_mgr.load_entries()
        assert len(loaded) == 2
        assert loaded[0].version == "v0.1.6" and loaded[1].version == "v0.1.5"
        assert "v0.1.6" in cl_mgr.get_current_version_label()

        # 验证 0 Token 更新意图识别（正例与负例）
        assert cl_mgr.is_update_query("暮暮你最近更新了什么呀？") is True
        assert cl_mgr.is_update_query("这次升级多了啥新功能") is True
        assert cl_mgr.is_update_query("你现在是什么版本") is True
        assert cl_mgr.is_update_query("晚上吃什么火锅") is False
        assert cl_mgr.is_update_query("秃鹫号打捞怎么卖货") is False

        prompt_block = cl_mgr.format_for_prompt(limit=2)
        assert "★最新" in prompt_block and "版本更新感知工具" in prompt_block
        cmd_block = cl_mgr.format_for_command(limit=2)
        assert "v0.1.6" in cmd_block and "v0.1.5" in cmd_block

    print("  PASS: 版本更新日志热读取、版本自增与意图识别全部正常")

    print("\n全部离线单元测试通过！")


# === 2. 终端交互式模拟群聊（测试 Gemini 人设、本地表情包识别、/总结） ===
async def run_interactive_chat() -> None:
    from core.llm import GeminiLLM

    if not settings.gemini_api_key or settings.gemini_api_key == "your_gemini_api_key_here":
        print("错误：请先在根目录创建 .env 并填入有效的 GEMINI_API_KEY。")
        return

    test_db_path = BASE_DIR / "data" / "Memory_test.db"
    store = MemoryStore(test_db_path)
    llm = GeminiLLM(settings)
    group_id = 100001

    print("=" * 60)
    print(f"及其喵本地群聊模拟器（测试库: {test_db_path.name}，不影响正式 Memory.db）")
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
                msgs = store.get_recent_messages(group_id, limit=80)
                print(f"\n[{settings.bot_name}] 正在翻看最近 {len(msgs)} 条记录...")
                summary = await llm.summarize_chat(messages=msgs, scope_label=f"最近 {len(msgs)} 条消息")
                print(f"\n[{settings.bot_name}]:\n{summary}")
                continue

            if raw.startswith("/记住"):
                parts = raw.split(maxsplit=2)
                if len(parts) < 3:
                    print("用法：/记住 昵称 备注内容")
                    continue
                nick, memo = parts[1], parts[2]
                fake_uid = abs(hash(nick)) % 1_000_000 + 10000
                store.upsert_user_profile(group_id, fake_uid, nick, memo)
                print(f"[{settings.bot_name}]: 记在小本本上啦喵~ 「{nick}」：{memo}")
                continue

            images: list[PreparedImage] = []
            silent_only = False
            sender = "测试群友"
            content = raw

            if raw.startswith("/img "):
                rest = raw[5:].strip()
                # 支持用双引号包裹含空格路径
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
                images.append(PreparedImage(data=processed, mime_type="image/jpeg", source_url=str(img_path)))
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

            fake_uid = abs(hash(sender)) % 1_000_000 + 10000
            row_id = store.save_message(
                group_id=group_id,
                user_id=fake_uid,
                nickname=sender,
                role="user",
                content=content,
            )

            if silent_only:
                print(f"  (已记录群聊背景消息 -> {sender}: {content})")
                continue

            recent = store.get_recent_messages(group_id, limit=settings.context_limit + 1)
            recent_without_current = [m for m in recent if m.id != row_id][-settings.context_limit :]
            profiles = store.get_group_profiles(group_id)

            reply = await llm.chat_reply(
                recent_messages=recent_without_current,
                current_sender=sender,
                current_content=content,
                images=images,
                profiles=profiles,
                is_direct=True,
            )
            store.save_message(
                group_id=group_id,
                user_id=99999,
                nickname=settings.bot_name,
                role="assistant",
                content=reply,
            )
            print(f"\n[{settings.bot_name}]: {reply}")
    finally:
        store.close()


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
        print(f"\n[MockNapCat] 机器人已连接！当前测试群号={group_id}（请确保 .env 的 ALLOWED_GROUPS 包含 {group_id}）")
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
        run_unit_tests()
    elif mode == "chat":
        asyncio.run(run_interactive_chat())
    elif mode == "mock-napcat":
        gid = int(sys.argv[2]) if len(sys.argv) > 2 and sys.argv[2].isdigit() else 100001
        asyncio.run(run_mock_napcat(gid))
    else:
        print("未知模式，请使用: unit | chat | mock-napcat")
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
