# MUAI 人设蓝图与提示词自定义指南

> 本文面向希望在本仓库基础上**定制专属角色（人设蓝图、说话习惯、提示词模板、词典与表情包库）**的开发者与用户。  
> 整个角色表达层与核心代码（`src/`）完全解耦：**不需要改一行 Python 代码**，即可打造全新性格的跨平台陪伴机器人。

---

## 一、核心架构：三层分离（先看懂再改）

```text
ChatRobot/
├── personas/<角色ID>/persona.md    # 【第一层：静态蓝图】性格行为、作息旋钮、P1-P7 态势短句（修改后需重封存）
├── instances/<实例ID>/             # 【第二层：运行活体】只读 id_snapshot.md + 长期记忆 memory.db + 自我知识库
├── prompts/                        # 【第三层：热加载提示词与词典】改完保存即生效，无需重启
│   ├── chat/                       #   对话拼接模板、字数节奏、识图、联网搜索与兜底台词
│   ├── background/                 #   群聊总结、夜间日记、主动分享、兴趣演化、长期笔记、周度漂移
│   ├── lexicon/                    #   口癖池、投喂食物词典、热梗词典、唤醒关键词、互动动作规则
│   └── skills/                     #   视频阅读（中立客观汇总）与可插拔领域攻略模板
└── stickers/                       # 【配套视觉层】情绪分桶表情包图库（日常桶 + `_` 规则触发桶）
```

> **为什么需要“蓝图 + 只读快照”？**  
> 机器人运行期会产生大量记忆、兴趣和日记（存在 `instances/<id>/memory.db`），而核心人设封存在只读且带 SHA-256 校验的 `instances/<id>/id_snapshot.md` 中，防止后台学习任务改写或污染底层人格。**严禁直接手改 `id_snapshot.md`**，改完蓝图后请使用内置工具无损重封存。

---

## 二、人设蓝图自定义（`personas/<角色ID>/persona.md`）

可参考内置示例 [ChatRobot/personas/mumu/persona.md](../ChatRobot/personas/mumu/persona.md) 新建自己的角色目录（如 `ChatRobot/personas/my_bot/persona.md`）。

### 2.1 文件结构：YAML 头部 + Markdown 正文

```markdown
---
persona_id: my_bot
version: "v1.0"
display_name: "小白"
aliases:
  - "白白"
  - "小助手"
baseline_model_note: "短句口语、温和毒舌的日常陪伴调校"

knobs:
  mood_baseline: 68            # 情绪自然回弹基线 (0~100)
  mood_sensitivity: 0.75       # 情绪波动敏感度 (0.1~2.0)
  energy_drain_rate: 1.0       # 互动精力消耗倍率
  energy_recover_rate: 1.1     # 静默/休眠精力恢复倍率
  sleep_hours: [1, 8]          # 本地作息休眠时段 [开始小时, 结束小时)（支持跨午夜如 [23, 7]）
  proactive_level: 0.55        # 主动分享倾向 (0~1)
  ignored_backoff_threshold: 2 # 主动冒泡连续被忽略几次后触发退避
  curiosity_ratio: 0.45        # 对新话题产生兴趣的倾向
  mild_dissent_level: 0.60     # 轻微唱反调/吐槽倾向
  reply_conciseness: 0.75      # 回复精炼度 (越高越短平快)
  diary_tone: "lively_teasing" # 夜间日记口吻标签
  video_focus: "memes_and_banter" # 看视频时的偏好关注点
  owner_dm_leniency: 0.75      # 主人私聊在低社交电量时的宽容度

cue_overrides:
  P1: ["极度犯困时的 1~2 条备选短句（每条严格 <= 45 字）"]
  P2: ["低社交电量但对着熟人愿意搭两句腔的短句"]
  P3: ["想接梗吐槽但克制收住半句的短句"]
  P4: ["原本有点蔫被稍微逗松的短句"]
  P5: ["带点好奇与轻微唱反调拆台的短句"]
  P6: ["察觉主人情绪低落时安静陪伴的短句"]
  P7: ["状态舒展、正常随口接话的短句"]
---

【性情与表达习惯】
...

【情绪反差（别用同一种“温和开心”应付所有话题）】
...

【诚实与分寸】
...

【参考语气（不要照抄原话）】
- 对方：...
  不要：...
  改成：...
```

### 2.2 写好人设正文的 4 条黄金法则（防“AI 味”与翻译腔）

1. **用「触发场景 → 具体动作 → 禁区」替代抽象形容词**
   - ❌ 空泛写法：`性格傲娇、元气满满、机灵暖心`（大模型看到“傲娇”只会套油腻模板“哼！才不是为了你呢笨蛋！”）。
   - ✅ 行为化写法：`被夸时嘴上轻描淡写推开（如“顺手的事”），但顺着话题继续聊；对方真累时先轻损半句破冰，随即简短实在地安抚，不说教、不喊“加油”`。
2. **用 5~7 组真实的「不要 / 改成」正反例句定调（权重最高）**
   - 大模型模仿例句风格远胜过理解规则。例句应覆盖**短促直说（5~10 字）、吐槽拆台、克制安慰、听不懂装傻**等不同节奏，避免每条都用相同的感叹词前摇（如全部 `哟/呜/嘿/啊这` 开头）。
3. **正文精炼、高信噪比（推荐 400~800 字）**
   - `persona.md` 会进入固定前缀（`system_instruction`）；严禁写入当前时间、实时数值或「本我/自我/超我」等心理学术语。
4. **`cue_overrides` 严守 45 字红线**
   - `MAX_TONE_CUE_CHARS = 45`，每条短句不要超过 45 字且不要含具体分数，避免运行时被截断；公开渠道（如 B 站评论区）仅使用中性 `P3 / P5 / P7` 池。

### 2.3 封存、切换与无损更新人设

```bash
cd ChatRobot

# 1. 预检蓝图语法与 SHA-256 指纹变化（不写入磁盘）
python tools/reseal_persona.py --persona my_bot --instance-id my_bot_main --dry-run

# 2. 正式封存或无损重封存（自动刷新只读 id_snapshot.md，绝不触碰已有 memory.db）
python tools/reseal_persona.py --persona my_bot --instance-id my_bot_main
```

随后在 `ChatRobot/.env` 中配置激活该实例并重启机器人：
```env
ACTIVE_INSTANCE_ID=my_bot_main
BOT_NAME=小白
BOT_ALIASES=小白,白白
COMMAND_PREFIX=小白
```

---

## 三、提示词模板自定义（`ChatRobot/prompts/`，全部热加载）

`prompts/` 下所有文件**修改保存后立即生效，无需重启机器人**。修改时请保留原有的 `{{...}}` / `{...}` 占位符与注释锚点。

### 3.1 对话层（`prompts/chat/`）

| 文件 | 职责 | 自定义注意事项 |
| :--- | :--- | :--- |
| `dialogue_cue_template.md` | 拼装固定前缀与动态尾部的核心骨架（含网感套话黑名单、无前摇直说规则） | **必须保留** `<!-- FIXED_PREFIX_SYSTEM_INSTRUCTION -->` 与 `<!-- DYNAMIC_TAIL_NEAR_LATEST_USER_MSG -->` 两条锚点；固定前缀严禁放时间/实时状态，否则会破坏前缀缓存 |
| `llm_prompts.md` | 按 `## [模板键名]` 分段存放字数档位、多气泡/表情包/PASS/口癖引导、静默识图、联网搜索、群友档案/主人记忆提炼与兜底台词 | 更换角色时可统一修改兜底台词的人称与口吻；`image_caption_prompt` 已区分表情包（15~25 字）与文字截图（40~60 字） |

### 3.2 后台学习与总结层（`prompts/background/`）

| 文件 | 用途 | 自定义提示 |
| :--- | :--- | :--- |
| `summary_prompt.md` | `/总结` 群聊或私聊记录总结 | QQ 不渲染 Markdown，请保持纯文本排版（如 `【核心话题】`），禁止 `**`、`#` 等标记 |
| `reflection_prompt.md` | 每日夜间反思与第一人称日记（默认走 `GEMINI_REFLECTION_MODEL` / 主模型） | 建议保持 150~260 字（代码硬上限 280 字），贴合角色口吻且禁写成工作总结 |
| `proactive_prompt.md` | 主动日常/视频分享评估与文案 | 禁早安晚安/营销号腔，像朋友顺手丢链接随口提一句 |
| `interest_prompt.md` | 从群聊与看过的视频提炼可培养兴趣 | 保持低噪过滤，水群寒暄返回空数组 |
| `knowledge_prompt.md` | 实例自我长期笔记归档与冲突更新 | 保持严格去重与来源可信度分级 |
| `drift_check_prompt.md` | 7 天周度风格漂移检查（含口头禅复读自检） | 仅做提醒记录，不改写原始蓝图 |

### 3.3 热加载词典层（`prompts/lexicon/`）

| 文件 | 格式语法 | 说明 |
| :--- | :--- | :--- |
| `catchphrases.txt` | `口癖短语 \| 适用语境说明` | 建议 8~12 条短词碎片；由 `.env` 的 `CATCHPHRASE_PROBABILITY` 控制概率（正经提问模式自动屏蔽） |
| `foods.txt` | `食物名/别名1/别名2 \| 饱食度增量 \| 情绪增量 \| 简短反应` | 供 `/投喂` 与自然语言投喂工具使用；情绪增量为负数表示讨厌/黑暗料理 |
| `memes.txt` | `梗词1,梗词2 \| 含义解释 \| 触发 或 静默` | 0 Token 本地匹配，命中才注入上下文；标记 `触发` 时出现即主动接话 |
| `attention_keywords.txt` | `关键词 \| 权重 \| 分组说明` | 0 Token 注意力软唤醒词（高分兴趣会自动同步合并，衰减不会误删手动词） |
| `keyword_stickers.txt` | `动作名 \| 表情编号或标签 \| 给 AI 看的触发场景说明` | 自然语言 Function Calling 互动发图规则 |

### 3.4 技能提示词层（`prompts/skills/`）

- **`video_watcher.md`**：B 站视频两段式理解的**阶段一中立客观汇总模板**。**严禁写入角色人设或口癖**，确保写入 `media_cache` 的客观事实可在 QQ、B 站及换人设后纯净复用。
- **`star_citizen_guide.md`**：领域 RAG 攻略技能配置与提示词（可直接仿照改造成任意游戏/专业知识库技能，并同步替换 `ChatRobot/knowledge/` 下的文档）。

---

## 四、表情包情绪分桶自定义（`ChatRobot/stickers/`）

`StickerManager` 会自动扫描 `ChatRobot/stickers/` 下的图片（支持 `.png` / `.jpg` / `.jpeg` / `.gif` / `.webp`），推荐按以下规则组织以大幅节省 Prompt Token：

1. **日常情绪桶（普通文件夹名，如 `开心/`、`傲娇/`、`吃瓜/`）**：
   - 文件夹名即暴露给模型的标签（建议控制在 **12~20 个**高区分度情绪桶）；
   - 同一情绪下可放多张图，发送时自动随机抽图且避开上一张，同时受会话级近 3 轮物理避重保护。
2. **规则触发桶（下划线 `_` 开头，如 `_困了晚安/`、`_冷热体感/`、`_特殊场景/`）**：
   - 日常对话**不占任何 Prompt Token**；仅当当前消息命中对应场景关键词时，0 Token 动态并入本轮候选列表。
3. **低频降权图（文件名前加 `low_`）**：
   - 例如 `low_65_遇见讨厌.png`，在同桶随机抽图时权重降至 `0.25x`，保留丰富度但不抢戏。
4. **动作工具精确编号兼容**：
   - 文件名若以数字编号开头（如 `24_气到消音.png`），即使挪入情绪子目录，互动工具按编号 `24` 或原名 `气到消音` 依然能精确命中该单张图。

---

## 五、开源自定义快速自检清单

- [ ] 新角色蓝图保存在 `ChatRobot/personas/<name>/persona.md`，且 `cue_overrides` 每条 `<= 45` 字；
- [ ] 已运行 `python tools/reseal_persona.py --persona <name> --instance-id <id>` 完成封存，未手动编辑 `id_snapshot.md`；
- [ ] 修改 `dialogue_cue_template.md` 时完整保留了两条缓存锚点与 `{{...}}` 占位符；
- [ ] `prompts/skills/video_watcher.md` 保持无角色中立客观，`summary_prompt.md` 不含 Markdown `**`；
- [ ] 已在 `ChatRobot/.env` 更新 `ACTIVE_INSTANCE_ID`、`BOT_NAME`、`BOT_ALIASES`、`COMMAND_PREFIX`；
- [ ] 在 `ChatRobot/` 目录下运行 `python -m unittest discover -s tests -v` 全部通过（若改了 `stickers/` 桶数量或默认人设，按需调整对应断言）。
