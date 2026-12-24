# 及其猫（MUAI v0.4.2）学习、记忆与状态恢复说明文档

> **适用版本**：`v0.4.2`
> **文档目的**：梳理当前项目中全部记忆、学习与人格演化模块的运行状态、触发方式、存储位置与隐私边界，便于日常运维与后续按需启用后台自动演化循环。

---

## 一、总览：当前运行状态分层

| 分类 | 模块 | 当前状态 | 触发方式 | 是否主动私聊报告 | 存储位置 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **已运行** | 群友性格与关系成长 | ✅ 已接入主循环 | 每满 `PROFILE_GROWTH_INTERVAL` 条消息后台静默触发，或管理员发 `/提炼档案` | 否（仅手动指令时回复） | `instances/<id>/memory.db` (`user_profiles`, `user_relations`) |
| **已运行** | 主人深层记忆提炼 | ✅ 已接入主循环 | 每满 `OWNER_MEMORY_SYNC_INTERVAL` 条主人私聊静默触发，或主人发 `/同步主人记忆` | 否（仅手动指令时回复） | `instances/<id>/memory.db` (`owner_memories`) |
| **已运行** | 会话热梗学习 | ✅ 已接入主循环 | 群友/管理员发送 `/学梗 <词> <意思> [触发]` | 仅当场确认指令 | `instances/<id>/memory.db` (`session_memes`) + `prompts/lexicon/memes.txt` |
| **已运行** | 共享攻略知识库索引 | ✅ 已接入主循环 | 启动时增量同步，或管理员发 `/更新知识库` | 仅手动指令时回复 | `ChatRobot/knowledge/` → `ChatRobot/runtime/knowledge.db` |
| **已运行** | 可培养兴趣演化 | ✅ 已接入后台定时循环 | 单群累计 `INTEREST_EVOLUTION_INTERVAL_MESSAGES`（默认 25）条有效消息触发评估；每日自动衰减 7 天未提及兴趣 | 否（静默写库与日志） | `instances/<id>/memory.db` (`interests`) |
| **已运行** | 夜间反思与慢校准 | ✅ 已接入后台定时循环 | 每日 `REFLECTION_TRIGGER_HOUR`（默认 `03:00`）或长离线惰性补跑（零事件 0 Token 跳过） | 否（静默写时间线与日志） | `instances/<id>/memory.db` (`self_timeline`, `global_state`) |
| **已运行** | 周度风格漂移检查 | ✅ 已接入后台定时循环 | 每 7 天自动对照 `id_snapshot.md` 与近 7 天日记检查（零日记 0 Token 跳过） | 否（仅记录 `drift_note`） | `instances/<id>/memory.db` (`self_timeline`) |
| **已运行** | 自我知识库与快照回滚 | ✅ 已接入后台定时循环 | 单群累计 `SELF_KNOWLEDGE_INTERVAL_MESSAGES`（默认 40）条有效消息触发归档；每日产出新日记/笔记时自动 zip 快照 | 否（静默原子写盘） | `instances/<id>/knowledge/auto_learned/` 与 `snapshots/` |

> **汇报策略总原则**：所有后台学习与记忆任务默认**静默执行并记录到 `ChatRobot/logs/bot.log`**，不主动发 QQ 消息打扰；**仅当任何前台或后台 LLM 调用发生异常报错时**，`LLMErrorReporter` 会自动归档至 `ChatRobot/logs/llm_errors.log`（及 `.jsonl`）并按冷却周期向主人发送私聊告警。

---

## 二、当前正在运行的 4 项学习与记忆功能

### 1. 群友性格与关系自动成长（`core/profile_growth.py`）
- **能力**：定期回顾单个会话自上次水位线以来的新聊天记录，增量提炼活跃成员的性格/喜好标签（`traits`）以及群友之间的互动关系（`user_relations`）。
- **触发条件**：
  - 自动：在 `.env` 开启 `AUTO_PROFILE_GROWTH=true` 时，每累积 `PROFILE_GROWTH_INTERVAL`（默认 `50`）条新消息在后台静默运行。
  - 手动：管理员发送 `暮暮 /提炼档案` 或 `暮暮 /成长`。
- **查看与管理**：`/看档案`、`/记住 [@群友] <备注>`、`/忘记`、`/关系 @A @B <关系>`、`/忘关系`。
- **隔离边界**：严格按 `session_id` 分群隔离，A 群的档案与关系不会串到 B 群。

### 2. 主人深层记忆自动提炼（`core/owner_memory.py`）
- **能力**：从主人一对一私聊中自动提取生日、纪念日、长期偏好、近期重要状态与约定，按隐私级别跨群安全复用（如纪念日当天在白名单群自动高亮提醒）。
- **触发条件**：
  - 自动：在 `.env` 开启 `ENABLE_OWNER_MEMORY=true` 时，每累积 `OWNER_MEMORY_SYNC_INTERVAL`（默认 `6`）条主人私聊自动后台同步。
  - 手动：主人发送 `/同步主人记忆`。
- **隐私红线（Fail-Closed）**：
  - 缺省默认 `share_in_group = False`（仅限私聊，绝不外传群聊）；
  - 单批私聊中只要出现“私密 / 保密 / 别告诉别人 / 仅私聊”等关键词，**整批强制私密**；
  - 公开渠道（`AdapterCapabilities.is_public_channel=True`）物理剥离全部主人记忆。
- **管理指令（仅限 `OWNER_QQ` / `OWNER_IDS`）**：`/记主人 [私密] <内容>`、`/看主人记忆`、`/忘主人记忆 <ID/词>`、`/同步主人记忆`。

### 3. 会话热梗学习（`core/content_assets.py` + `session_memes`）
- **能力**：支持群内即时教机器人识别黑话、谐音梗与内部梗，并可设为自动触发接梗。
- **常用指令**：`/学梗 <词> <意思> [触发]`、`/看梗`、管理员 `/忘梗 <词>`；全局静态词典可直接热编辑 `ChatRobot/prompts/lexicon/memes.txt`。

### 4. 共享攻略知识库增量学习（`core/knowledge/store.py` + `skills/star_citizen_guide/`）
- **能力**：扫描 `ChatRobot/knowledge/` 下的 `.md` / `.txt` / `.pdf` 文档，自动分段并调用 Embedding 接口建立增量向量索引至 `ChatRobot/runtime/knowledge.db`，同时支持向量 + 词法混合检索。
- **触发方式**：机器人启动时 `skills.startup_all()` 自动增量同步；新增/修改攻略文件后，管理员可发 `/更新知识库` 立即刷新。
- **使用方式**：直呼提问命中阈值时自动注入上下文并调低采样温度减少幻觉，或主动发 `/查攻略 <问题>` 检索。

---

## 三、已接入后台定时循环的 4 项 MUAI 长期学习模块

以下模块已在 `BotBrain.start_background_services()` 中通过 `_learning_loop()` / `run_learning_tick()` 正式接入后台常驻定时循环（默认每 `LEARNING_TICK_SECONDS=600` 秒巡检一次，启动后延迟 60 秒首次巡检，全部支持 `.env` 热开关；且严格仅读取脱敏群聊素材，绝不触碰私聊原话）：

### 1. 可培养兴趣演化（`core/persona/interests.py`）
- **机制**：基于 `prompts/background/interest_prompt.md` 与原生 Structured Outputs（`INTEREST_RESPONSE_SCHEMA`），对近期对话片段做离散分值调整（`-10 / -5 / 0 / +5 / +10`）与第一人称短看法记录；同义主题自动合并，空数组零写库，畸形输出安全丢弃。
- **遗忘与唤醒**：超过 7 天未提及的兴趣自动扣分衰减；高分（`>= 60`）活跃兴趣自动以 `source="interest"` 合并进 0 Token 注意力唤醒词池，衰减移除时绝不误删 `prompts/lexicon/attention_keywords.txt` 中的手动固定词（`source="manual"`）。
- **反回音室**：依据人设旋钮 `curiosity_ratio` 提供独立冷门探索配额计算接口。

### 2. 夜间反思与慢语义校准（`core/persona/reflection.py`）
- **机制**：在每日休眠窗口（默认 `03:00`，支持长离线惰性单次补跑与同日防重）回顾当日**脱敏后**的时间线与对话摘要（绝不读取 `OwnerMemoryService` 私密原话），产出：
  - `daily_diary`：1–3 句第一人称短日记写入 `self_timeline`；
  - `tomorrow_mood_shift`：离散档位 `-2..+2` 限幅映射为 `tomorrow_mood_bias`（`-10..+10`），校准次日情绪基线；
  - `owner_signal`：识别主人“表面平静但可能低落”的线索，存入 `global_state.owner_signal_note`（24–36 小时自动过期），仅在次日 `owner_dm` 私聊中触发 `P6` 轻声陪伴，**原文绝不进动态尾部、群聊 `/状态` 严格隐藏**。
- **0 Token 跳过**：当日无新事件且无新对话摘要时直接跳过，不消耗任何 API 额度。

### 3. 独立周度风格漂移检查（`core/persona/reflection.py`）
- **机制**：每 7 天对照只读人设快照（`id_snapshot.md`）与近 7 天 `daily_diary`，检查是否出现过度迎合、演过猛或滑向客服腔；仅在 `self_timeline` 写入 `drift_note` 供人工查看，**严禁修改 `id_snapshot.md`**。

### 4. 实例自我知识库与快照回滚（`core/knowledge/maintainer.py`）
- **定位**：与共享攻略库（`ChatRobot/knowledge/` → `runtime/knowledge.db`）严格解耦，专职沉淀单个伙伴实例的共同经历（`shared_events`）、内部梗（`memes`）与参考笔记（`references` / `general`），以人类可读可改的 Markdown + YAML frontmatter 存于 `instances/<id>/knowledge/auto_learned/`。
- **安全管线（`prepare → validate → commit`）**：
  - `trivial_chat` / `already_covered` 强制降级为 `ignore`；
  - `low` 可信度来源严禁覆盖或废弃 `high` / `shared_experience` 条目；
  - 全部通过临时文件 + `os.replace` 原子写盘，旧条目仅软标记 `status: deprecated` 绝不物理删除；
  - 内置 `zipfile` 轻量快照（`create_snapshot` / `list_snapshots` / `restore_snapshot`）与轮转策略，回滚时绝不触碰 `id_snapshot.md`。
- **当前已生效部分**：群聊检索热梗时已自动合并 `auto_learned/memes/`（过滤 `deprecated` 并与 `session_memes` 去重）。

---

## 四、配套运行机制：精力/社交电量恢复与防刷屏护栏

为了让多群长期挂机保持克制与自然连续性，`core/persona/state.py` 采用以下本地 0 Token 确定性机制：

1. **只对实际互动扣精力**：普通群聊“路过围观”消息（`engaged=False`）不扣精力、不扣社交电量、不刷新 `last_active_ts`；仅在被直呼、私聊或真正触发插话回复时（`engaged=True`）结算消耗。
2. **双层 20 分钟时间窗限幅**：单群 20 分钟内最多拉扯 `mood ±10`、`social_battery ±15`、`energy ±10`；跨所有群全局 20 分钟封顶 `mood ±15`、`social_battery ±22`、`energy ±14`，防止多活跃群并发抽干电量。
3. **精准增量恢复（以 `updated_at` 结算，杜绝重复计息）**：
   - **社交电量**：按 2 小时半衰期向 `85` 平滑指数回弹；
   - **精力**：白天距上次实际互动静默满 **5 分钟**后以约 `+5/h` 缓慢恢复（上限 `90`）；夜间休眠时段（`sleep_hours: [1, 8]`）以约 `+18/h` 快速恢复。
4. **低电量概率静默休整期**：当 `min(social_battery, energy) <= 35` 时，普通群聊按 `25%–70%` 概率触发 **5–15 分钟**静默休整期（不回复群消息以自然回血，但斜杠/管理指令与主人私聊始终放行）。
5. **查看实时状态**：发送 `暮暮 /状态`（精简 7 项核心指标，展示前自动实时结算最新水位）或 `暮暮 /详细状态`（完整运维面板）。

---

## 五、后台定时演化热开关配置（`.env`）

以下参数全部支持修改 `.env` 后自动热重载，无需重启机器人：

```env
ENABLE_AUTO_LEARNING_LOOP=true             # 总开关：后台长期学习定时循环
LEARNING_TICK_SECONDS=600                  # 后台巡检心跳间隔（秒，最小 60）
ENABLE_INTEREST_EVOLUTION=true             # 1. 可培养兴趣演化与 7 天衰减
INTEREST_EVOLUTION_INTERVAL_MESSAGES=25    # 单群累计多少条有效消息触发一次兴趣评估
ENABLE_DAILY_REFLECTION=true               # 2. 每日夜间反思与慢语义校准
REFLECTION_TRIGGER_HOUR=3                  # 每日反思触发小时（0-23，默认凌晨 3 点）
ENABLE_WEEKLY_DRIFT_CHECK=true             # 3. 独立周度风格漂移检查
ENABLE_SELF_KNOWLEDGE_MAINTENANCE=true     # 4. 实例自我知识库自动归档与每日快照
SELF_KNOWLEDGE_INTERVAL_MESSAGES=40        # 单群累计多少条有效消息触发一次知识库归档
```
