# MUAI · 暮暮

> **MUAI（Multi-platform Unified Agent Interface，多平台统一智能体接口）** — 单一生命体跨平台陪伴机器人本体

[![Version](https://img.shields.io/badge/dynamic/regex?url=https%3A%2F%2Fraw.githubusercontent.com%2FYulino05%2FGeminiChatRobot%2Fmain%2Fdocs%2FUPDATELOG.md&search=%23%23%20(v%5B0-9%5D%2B%5C.%5B0-9%5D%2B%5C.%5B0-9%5D%2B)&replace=%241&label=version&color=blue)](../docs/UPDATELOG.md)
[![Python](https://img.shields.io/badge/python-3.13%2B-3776AB)](./pyproject.toml)

基于 **Google Gemini API (`google-genai 3.x`)** 与 **MUAI 生命实例架构** 构建的多平台轻量级聊天陪伴机器人（内置 **NapCatQQ OneBot v11** 与 **B 站评论区 `@` 互动** 双外设，配套 100% 平台无关的 `adapters/common/` 基础设施以便后续扩展微信 / Discord / Telegram），主打「像真人群友一样自然聊天、有独立情绪/精力/饱食度与长期成长」、严格按群与公开渠道隔离隐私、低 Token 成本运行。

---

## 核心特性

### 1. MUAI 生命实例与拟人陪伴
- **蓝图与生命实例分离**：人设蓝图（`personas/<name>/persona.md`）与运行期实例（`instances/<instance_id>/`）严格解耦；支持内存试聊预览与 SHA-256 只读封存校验（`id_snapshot.md`），确保人格底色稳定不漂移（自定义角色与全套提示词说明见 [docs/PERSONA_AND_PROMPTS_GUIDE.md](../docs/PERSONA_AND_PROMPTS_GUIDE.md)）。
- **全局单一状态机 (`core/persona/state.py`)**：纯本地 0 Token 物理启发情绪/精力/饱食度引擎（SQLite `schema_version=5`），内置单群与全局 20 分钟时间窗双限幅、路过围观不耗精力、低电量 5–15 分钟概率静默休整、2 小时半衰期回弹、常规/饭点/休眠三段饱食度懒衰减、吃撑拦截（`>=95`）、P1–P7 张力短句合成与动静分离对话模板。
- **投喂交互与食物词典**：热加载 `prompts/lexicon/foods.txt`，支持 `/投喂 <食物>`（0 Token 反馈）与自然语言投喂工具 `FeedBotAction`（Function Calling 自动配表情包）；极端饥饿/刚吃撑时才在动态尾部融合 `<=40` 字体感，正常区间 0 额外文本。
- **可培养兴趣、夜间反思、周度漂移与自我知识库后台循环**：四大长期学习模块已接入后台定时巡检（全支持 `.env` 热开关），仅读取脱敏群聊素材；自省/学习提问 0 Token 注入真实数据（日记仅主公私聊可见，群聊仅共享兴趣与笔记），并区分「提问模式 / 闲聊模式」自动屏蔽正经提问时的随机口癖。
- **友军机器人互聊熔断 (`BOT_PEER_USERS`)**：支持配置群内其他机器人 QQ，最多连续互聊 2 轮、每轮强制间隔 8–15s，超限自动进入 4 分钟互聊冷却，杜绝无限刷屏。
- **分活跃度随机窗口监听与直呼 5 分钟常驻 (`core/listening_window.py`)**：QQ 等多人群组采用 `DORMANT`（静默省电）/ `RANDOM_WINDOW`（随机窥屏 `90~180s`）/ `ACTIVE_DIRECT`（直呼/指令穿透触发 5 分钟常驻并支持回复续期）三态状态机，按实时精力与社交电量动态反推开窗概率、带 `90s` 防刷屏冷却与 `15` 条静默纯文本环形微缓存（支持 `.env` 热开关 `ENABLE_WINDOWED_LISTENING`）。
- **B 站评论区双向交互与跨平台视频阅读**：
  - 四层解耦架构（`adapters/common/` 100% 平台无关 → `integrations/bilibili/` 纯协议与 WBI 签名 → `adapters/bilibili/` 评论区 `@` 外设 → `skills/video_watcher/` 跨平台视频阅读）；
  - 独立小号扫码登录（`python tools/bili_login.py`），默认保守策略 `ENABLE_BILIBILI_ADAPTER=false`、`BILI_COMMENT_MODE=at_only`、`BILI_DRY_RUN=true`，内置多维滑窗限流、跨重启 `rpid` 防重、HTTP 412/风控码 6 小时自动熔断并私聊告警主公；
  - 视频理解严格「先客观汇总入 `media_cache`、再交 `BotBrain` 主观评价」，支持 QQ / B 站共享二次 0 Token 缓存，并可选开启低频自主只读刷 B 站（`ENABLE_BILI_AUTO_BROWSE`），仅向 QQ 主公私聊分享推荐语与视频直链。
- **主动日常分享 (`core/persona/lifecycle.py`)**：内置 7 项本地硬门禁、防打扰退避、素材去重、饭点低频饥饿素材与异常零脏写保护。
- **实例自我知识库与快照回滚 (`core/knowledge/maintainer.py`)**：遵循 `prepare → validate → commit` 原子写入与可信度防越权，支持 zip 快照回滚。

### 2. 拟人化群聊体验
- **多气泡分段连发**：日常回复自动拆成 1~3 条短气泡，按字数模拟打字间隔发送，并去掉单句末尾刻板中文句号。
- **自主潜水 `[PASS]`**：随机插话命中但判断话题不适合插嘴时，模型可静默跳过，消除尬聊感。
- **0 Token 反重复引擎 (`core/reply_pipeline.py`)**：自动扫描本会话近期回复的起手词、连续句尾语气词（`喵/捏/~`）与近 3 轮已发表情包标签，仅在动态尾部注入避重约束并物理过滤近期表情包，零额外常驻 Token 且不破坏固定前缀缓存（支持 `ENABLE_REPLY_ANTI_REPEAT` 热开关）。
- **纯表情包回复 & 情绪分桶图库 (`stickers/`)**：支持只甩表情包不打字；内置 71 张 Q 版猫娘图并按 **14 个日常情绪桶 + 3 个 `_` 前缀 0 Token 规则触发桶**（`_困了晚安` / `_冷热体感` / `_特殊场景`）组织，支持 `low_` 前缀降权抽图、动态子集释义渲染与会话冷却避重。
- **`+1` 复读队形（0 Token）**：检测到 2 位以上不同群友连发相同短句时小概率免费跟风复读。
- **动态插话、注意力关键词唤醒与热聊追问加速**：平时降频克制、主人/连续对话自动提频，并由 `prompts/lexicon/attention_keywords.txt` 与话头延续度实现 0 Token 注意力唤醒；刚回复后的活跃窗口内被追问自动切为极速合并与快响应。
- **连发消息合并**：短时间内同一触发者连发的多条消息会合并成一次上下文统一回复，省 Token 且不被打断。

### 3. 多模态理解与联网能力
- **图片与动图识别**：自动转码透明底 PNG/WebP，动态 GIF/WebP 抽取首/中/尾 3 帧横向拼接供模型看懂动图梗；后台静默识图走 `GEMINI_BG_MODEL` + `thinking_level="minimal"`（区分表情包 15~25 字 / 文字截图 40~60 字），并带 SHA256 哈希缓存（同一表情包永久只识图一次）。
- **实时联网搜索**：支持 `暮暮 /搜索 <问题>`（兼容 `/查梗`、`/搜`、`/联网查`）调用 Gemini Google Search Grounding 实时检索最新信息与网络热梗。
- **0 Token 热梗/谐音词典**：本地按需匹配 `prompts/lexicon/memes.txt` 与本群 `/学梗` 词条，命中才注入 Prompt。

### 4. 长期记忆、安全隔离与本地知识库
- **全平台白名单默认拒绝（Fail-Closed）**：未加入白名单的群聊与私聊默认拦截，不自动回复。
- **严格按群隔离记忆 (`instances/<id>/memory.db`)**：普通群友的消息流水、性格、备注与关系严格按群隔离，绝不跨群串台；支持 SQLite schema v3 幂等迁移。
- **主人全局深层记忆 (`core/owner_memory.py`)**：仅针对 `OWNER_QQ` 开放的跨群深层记忆胶囊——缺省默认仅限私聊，单批私聊出现保密词时整批强制私密；纪念日当天跨群自动高亮提醒，非相关闲聊时 0 Token 静默。
- **应用层上下文注意力 (`core/context_attention.py`)**：0 Token 五维打分（时间衰减 / 线程亲和 / 话题重叠 / 信息密度 / 主人权重），按「核心焦点 / 群聊氛围背景」分层注入 Prompt。
- **星际公民本地 RAG (`runtime/knowledge.db`)**：支持将 `.md` / `.txt` / `.pdf` 攻略放入 `knowledge/`，使用 `gemini-embedding-001` 增量向量化与语义+关键词混合检索。

### 5. 解耦互动工具 & 热修机制
- **自然语言互动工具（Function Calling）**：通过 `src/actions/` 与 `prompts/lexicon/keyword_stickers.txt` 配置动作规则（如自然语言让暮暮“攻击”某位群友，自动 `@` 对方并发送对应表情包）。
- **全运行时热修**：`.env`、提示词模板、词典、互动工具规则和表情包目录修改保存即刻生效，无需重启。
- **单实例保护 & 消息去重**：内置 OS 文件锁（`runtime/bot.lock`）防止误双开重复回复，并对 `(session_id, message_id)` 做事件去重。

---

## 目录结构

```text
ChatRobot/
├── start.bat                   # Windows 一键启动脚本（CRLF）
├── pyproject.toml              # 工程配置（动态版本同步自 docs/UPDATELOG.md）
├── requirements.txt            # Python 依赖清单
├── .env.example                # 配置模板（复制为 .env 后填写）
├── personas/                   # 纯声明式人设蓝图（不随运行期改写）
│   └── mumu/persona.md
├── instances/                  # 运行期生命实例（默认加入 .gitignore）
│   └── mumu_main/              # 含 id_snapshot.md、memory.db、knowledge/、snapshots/
├── prompts/                    # 全部支持热修改（按用途分层）
│   ├── chat/                   # 对话层模板（llm_prompts.md、dialogue_cue_template.md）
│   ├── background/             # 后台任务提示词（summary / interest / reflection / drift_check / proactive / knowledge）
│   ├── lexicon/                # 词典与规则（attention_keywords / catchphrases / foods / keyword_stickers / memes）
│   └── skills/                 # 可插拔技能提示词（star_citizen_guide.md、video_watcher.md）
├── stickers/                   # 本地表情包分桶图库（14 个日常情绪桶 + 3 个 `_` 前缀规则触发桶，支持 `low_` 降权）
├── knowledge/                  # 共享攻略知识库文档（.md/.txt/.pdf）
├── runtime/                    # 运行时锁、凭证、防重表与共享向量索引（bot.lock、knowledge.db 等）
├── logs/                       # 运行日志（bot.log 主业务 7 天 / error.log 告警异常 14 天 / http.log 底层网络 3 天；llm_errors.log 归档报错）
├── tools/                      # CLI 工具（dev_cli.py 调试；bili_login.py B 站扫码登录；reseal_persona.py 一键无损重封存人设）
├── tests/                      # 模块化离线单元测试与端到端联调套件（233 项，兼容 unittest / pytest，自动隔离不写 logs/）
└── src/                        # 「大脑 (core) + 外设 (adapters) + 协议 (integrations) + 技能 (skills) + 工具 (actions)」解耦架构
    ├── main.py                 # 启动入口：精简彩色终端日志 + 单实例锁 + 组装 BotBrain + 并发挂载外设
    ├── core/                   # 【大脑】全平台通用（零平台协议依赖）
    │   ├── brain.py            # 大脑主装配器 BotBrain、公共入站编排与后台生命周期入口
    │   ├── learning_scheduler.py # 长期学习、watched_video 闭环、自主刷 B 站与主动陪伴调度器
    │   ├── trigger_policy.py   # 群聊门控、物理信号、触发仲裁与自省/主人记忆上下文拼装
    │   ├── reply_pipeline.py   # 连发聚合、上下文筛选、模型生成与多气泡派发管线
    │   ├── listening_window.py # 群聊分活跃度随机窗口与直呼 5 分钟常驻监听状态机（0 Token）
    │   ├── commands/           # 平台无关斜杠指令路由包（handler / memory_cmds / admin_cmds / bili_cmds）
    │   ├── config.py           # .env 解析、容错保护、原子写回与热重载
    │   ├── identifiers.py      # 跨平台命名空间 ID 规范化（qq:group:* / bilibili:group:* / ...）
    │   ├── protocol.py         # 跨平台统一消息模型（以 session_id 为会话键）与外设抽象接口
    │   ├── llm.py              # Gemini 多模态对话、Function Calling、看图、联网搜索与结构化输出
    │   ├── llm_error_reporter.py # LLM 报错诊断分类、Key 脱敏、logs 归档与主人私聊告警
    │   ├── context_attention.py # 0 Token 五维上下文注意力分层 + 关键词唤醒
    │   ├── owner_memory.py     # 主人全局深层记忆提炼与隐私分级跨群同步
    │   ├── profile_growth.py   # 后台成员性格与关系增量成长服务
    │   ├── pacing.py           # 冷却、动态插话、话量、连发合并、多气泡拆分与友军互聊熔断
    │   ├── content_assets.py   # 表情包目录扫描、口癖池、热梗词典与热加载食物词典
    │   ├── prompt_templates.py # 分段式 Markdown 提示词模板热读取器
    │   ├── changelog_tool.py   # 版本更新日志热读、动态版本号与 CLI/Git 同步工具
    │   ├── media.py            # 时间格式化、图片透明底转码与动图抽帧拼接
    │   ├── persona/            # MUAI 人格演化层（instance_manager / state / cue_renderer / interests / reflection / lifecycle）
    │   ├── memory/             # 模块化 SQLite 记忆层（schema v5 迁移 + 六大领域子仓库）
    │   └── knowledge/          # 通用本地 RAG 检索引擎与实例自我知识库维护（store / maintainer）
    ├── integrations/           # 【Layer 1 纯协议层】不依赖 core/brain
    │   ├── onebot_v11/         # OneBot DTO、API client、事件解析与协议契约
    │   ├── napcat/             # NapCat transport 与 QQGateway 组合实现
    │   └── bilibili/           # B 站扫码鉴权、WBI 签名(12h缓存)、URL/短链解析与只读/发评 API 客户端
    ├── skills/                 # 【Layer 3 可插拔领域技能】
    │   ├── base.py             # BaseSkill / SkillRegistry / SkillPromptInjection
    │   ├── star_citizen_guide/ # 星际公民本地 RAG 攻略技能
    │   └── video_watcher/      # 跨平台两段式视频阅读技能（Tier 1 字幕热评 + Tier 2 可选 ffmpeg 关键帧 + media_cache）
    ├── adapters/               # 【Layer 0 & 2 外设】只负责平台协议收发与通用防风控护栏
    │   ├── common/             # 100% 平台无关基础设施（凭证/多维限流/熔断/防重/文本清洗/休眠轮询器）
    │   ├── base.py             # 外设基类导出与新平台接入说明
    │   ├── qq/                 # 模块化 QQAdapter、工厂与回滚入口
    │   ├── napcat.py           # 兼容导出入口，继续指向 legacy QQ 实现
    │   ├── napcat_legacy.py    # 一个版本周期内保留的旧 QQ 实现
    │   ├── napcat_parser.py    # 旧 DTO 兼容包装，解析委托 OneBot 协议层
    │   └── bilibili/           # B 站评论区 `@` 双向外设（极薄胶水层 + DRY_RUN 演练模式）
    └── actions/                # 【可插拔互动工具包】
        ├── base.py             # ActionContext / ActionTool / ActionRegistry
        ├── keyword_sticker.py  # 自然语言 Function Calling 互动表情包工具
        ├── feed_bot.py         # 自然语言 Function Calling 投喂工具
        ├── repeat_plus_one.py  # 群聊 +1 复读队形工具
        └── bili_search.py      # B 站只读视频检索动作工具
```

---

## 快速开始

### 1. 环境准备
- Python **3.13+**（已验证兼容 Python 3.13.17，依赖 `google-genai>=3.0.0`）
- 已运行并启用 **OneBot v11 正向 WebSocket Server**（默认 `ws://127.0.0.1:3001`）的 NapCatQQ
- 有效的 Google AI Studio `GEMINI_API_KEY`

安装依赖：
```bash
pip install -r requirements.txt
```

### 2. 配置 `.env`
复制 `.env.example` 为 `.env`，至少填写以下关键项：
```env
NAPCAT_WS_URL=ws://127.0.0.1:3001
QQ_ADAPTER_IMPL=legacy
GEMINI_API_KEY=你的_Gemini_API_Key
GEMINI_MODEL=gemini-helium
GEMINI_THINKING_LEVEL=low
GEMINI_BG_THINKING_LEVEL=medium
ALLOWED_GROUPS=群号1,群号2
ALLOWED_PRIVATE_USERS=你的QQ号
OWNER_QQ=你的QQ号
ADMIN_USERS=你的QQ号
```
> `QQ_ADAPTER_IMPL` 只在启动时读取，默认使用 `legacy`。在完成 v0.5.8 观察和人工审批前，不要切换为 `modular`。除 NapCat 连接地址、代理和该适配器实现选择外，其余配置修改保存后都会在下一条消息到来时自动热重载。

### 3. 首次封存与后续人设重封存（MUAI 生命实例）
由于 `instances/` 默认不随 Git 提交，首次启动或后续修改 `personas/mumu/persona.md` 后，只需运行内置无损封存工具即可刷新只读 `id_snapshot.md` 与 SHA-256 指纹（**绝不触碰已有 `memory.db`**，首次启动会自动建库，表结构见 [docs/DATABASE_SCHEMA.md](../docs/DATABASE_SCHEMA.md)）：
```bash
python tools/reseal_persona.py --dry-run
python tools/reseal_persona.py
```

### 4. B 站独立小号登录（可选，用于评论区 `@` 互动与登录态视频阅读）
> 请务必使用 **B 站独立小号**，凭证文件默认位于 `runtime/bili_credentials.json`（已加入 `.gitignore`）。

- **方式 A（推荐）：终端二维码扫码登录**
  ```bash
  python tools/bili_login.py
  ```
  用手机 B 站小号扫码确认，脚本会自动获取 `SESSDATA` / `bili_jct` / `DedeUserID` / `refresh_token` 并原子写入 `runtime/bili_credentials.json`。
- **方式 B（备用）：手动提取浏览器 Cookie 写入凭证文件**
  1. 在浏览器登录 B 站独立小号，打开 `https://www.bilibili.com`；
  2. 按 `F12` → **Application / 存储** → **Cookies** → `https://www.bilibili.com`，复制 `SESSDATA`、`bili_jct`、`DedeUserID`（及可选 `buvid3`）；
  3. 手动创建 `runtime/bili_credentials.json` 并填入：
     ```json
     {
       "SESSDATA": "你的_SESSDATA",
       "bili_jct": "你的_bili_jct",
       "DedeUserID": "你的_UID",
       "buvid3": "可选_buvid3"
     }
     ```

### 5. 启动与安全停止
- **启动**：双击 `start.bat`（或在 `ChatRobot/` 目录执行 `python src/main.py`）。
- **安全停止**：在控制台窗口按 **`Ctrl+C`**，程序会取消待发任务、刷新并关闭 SQLite 数据库后安全退出。

---

## 常用指令一览

> 群聊默认需带前缀 **`暮暮`**（例如 `暮暮 /帮助`，可在 `.env` 的 `COMMAND_PREFIX` 修改），或 `@机器人` 后直接发 `/指令`；私聊支持直接发 `/指令`。

### 普通指令
| 指令 | 说明 |
| :--- | :--- |
| `暮暮 /帮助` | 查看当前会话可用指令菜单 |
| `暮暮 /投喂 <食物>` | 给暮暮投喂食物，0 Token 更新全局饱食度并获得人设短反馈（兼容 `/喂食`、`/feed`） |
| `暮暮 /看视频 <BV/链接>` | （QQ 侧）读取并客观总结 B 站视频（优先命中 `media_cache` 缓存） |
| `暮暮 /搜B站 <关键词>` | （QQ 侧）只读搜索 B 站视频并返回前 5 条链接 |
| `暮暮 /更新日志 [条数]` | 查看机器人近期版本更新内容（也可直接问「暮暮你最近更新了什么」） |
| `暮暮 /总结 [数量/时间]` | 总结聊天记录（如 `暮暮 /总结`、`暮暮 /总结 100`、`暮暮 /总结 今天`、`暮暮 /总结 6h`） |
| `暮暮 /查攻略 <问题>` | 检索 `knowledge/` 中的星际公民攻略并回答 |
| `暮暮 /搜索 <问题>` | 联网搜索最新信息或网络热梗并用人设口吻回答（兼容 `/查梗`、`/搜`、`/联网查`） |
| `暮暮 /看梗` | 查看本会话与全局热梗词典 |

### 管理员指令（`OWNER_QQ` 与 `ADMIN_USERS` 可用）
| 指令 | 说明 |
| :--- | :--- |
| `暮暮 /状态` | 查看精简版核心面板（版本/模型/当前情绪/当前饱食度/本会话记录/累计回复/识图缓存/插话概率，隐藏内部数值） |
| `暮暮 /详细状态` | 查看完整运行诊断（含模型分级、当前情绪/精力/社交电量数值、精确饱食度/上次投喂、表达避重、监听窗口与报错监控，群聊自动隐私隔离） |
| `暮暮 /猫薄荷` | 快速回满精力与社交电量、提振心情并立即解除低电量休整期（兼容 `/恢复精力`、`/回血`） |
| `暮暮 /静音` / `暮暮 /恢复` | 暂停或恢复机器人在当前会话的回复 |
| `暮暮 /清空上下文` | 清空当前会话聊天流水（保留长期印象与识图缓存） |
| `暮暮 /学梗 <词> <含义> [触发]` | 教本群专属新梗（末尾加 `触发` 表示出现该词自动接话） |
| `暮暮 /记住 [@群友] <备注>` | 记录指定成员（不 `@` 默认自己）的长期备注 |
| `暮暮 /关系 @A @B <描述>` | 记录两位群友之间的关系（群聊专用） |
| `暮暮 /看档案` | 查看本会话已记录的成员性格、备注与关系 |
| `暮暮 /忘记 [@群友]` / `/忘关系` / `/忘梗` | 清除对应成员档案、成员关系或本会话热梗 |
| `暮暮 /提炼档案` | 手动触发一次增量性格与关系提炼 |
| `暮暮 /加群` / `/删群` `<群号>` | 动态修改 `.env` 中的 `ALLOWED_GROUPS` 并即时热重载 |
| `暮暮 /加私聊` / `/删私聊` `<QQ/@人>` | 动态修改 `.env` 中的 `ALLOWED_PRIVATE_USERS` 并即时热重载 |
| `暮暮 /加友军` / `/删友军` `<QQ/@人>` | 动态修改 `.env` 中的 `BOT_PEER_USERS` 并即时热重载 |
| `暮暮 /看白名单` | 查看群/私聊/友军与 B 站白名单（严禁输出密钥） |
| `暮暮 /B站状态` | （QQ 侧）查看 B 站外设状态、演练模式、凭证 UID、发评余量与熔断状态 |
| `暮暮 /B站演练模式 <开\|关>` | （QQ 侧）热切换 `BILI_DRY_RUN=true/false` |
| `暮暮 /B站只读` / `/B站恢复` | （QQ 侧）手动熔断 B 站写通道切只读或解除熔断 |
| `暮暮 /B站刷一下` | （QQ 侧）手动触发一次按兴趣只读刷 B 站，并仅向 QQ 主公私聊发送视频直链 |
| `暮暮 /加演练模式B站视频` / `/删演练模式B站视频` `<BV/oid>` | （QQ 侧）动态修改 `BILI_ALLOWED_VIDEO_OIDS` 并即时热重载 |
| `暮暮 /加B站用户` / `/删B站用户` `<mid>` | （QQ 侧）动态修改 `BILI_ALLOWED_USER_MIDS` 并即时热重载 |
| `暮暮 /更新知识库` | 重新扫描 `knowledge/` 目录并增量更新向量索引 |
| `暮暮 /记更新 <主题> \| <要点1> ; <要点2>` | 直接录入一条新版本更新记录到 `docs/UPDATELOG.md`（自动递增版本并热生效） |

### 主人深层记忆指令（仅 `OWNER_QQ` 本人可用）
| 指令 | 说明 |
| :--- | :--- |
| `暮暮 /记主人 [私密] <内容>` | 手动写入主人全局记忆（如 `暮暮 /记主人 12月23日是我的生日`；加 `私密` 仅限私聊绝不外传） |
| `暮暮 /看主人记忆` | 查看已记住的主人深层记忆（群内调用时自动隐藏 `[仅私聊]` 条目防泄密） |
| `暮暮 /忘主人记忆 <ID或关键词>` | 按编号或关键词删除对应主人深层记忆 |
| `暮暮 /同步主人记忆` | 立即手动扫描主人私聊记录并提炼最新深层记忆 |

---

## 本地测试与调试

在 `ChatRobot/` 目录下运行：

```bash
# 1. 运行全部模块化离线单元与端到端测试（无需 API Key、无需 NapCat）
python -m unittest discover -s tests -v
python tools/dev_cli.py unit
# 仅跑单个测试模块：
python tools/dev_cli.py unit test_memory.py

# 2. 查看/录入版本更新日志（热生效，无需重启机器人）
python src/core/changelog_tool.py list 5
python src/core/changelog_tool.py add "本次更新主题" "要点1" "要点2"
python src/core/changelog_tool.py from-git --title "本次代码同步"

# 3. 终端模拟群聊（需配置 GEMINI_API_KEY，可测试人设、本地图片识别与 /总结）
python tools/dev_cli.py chat

# 4. 启动本地假 NapCat 服务器（配合另一个终端运行 python src/main.py 做端到端联调）
python tools/dev_cli.py mock-napcat 100001
```

---

## 常见问题

- **提示「检测到已有另一个实例正在运行」**：说明已有机器人窗口在运行，系统自动阻止双开以防重复回复；如需重启，请先在旧窗口按 `Ctrl+C` 退出后再启动。
- **如何排查运行问题**：常规业务流水查看 `logs/bot.log`（7 天，已过滤底层 HTTP 刷屏），告警与异常堆栈集中查看 `logs/error.log`（14 天），底层 HTTP/SDK 请求查看 `logs/http.log`（3 天）；模型调用报错会自动通过 QQ 私聊通知 `OWNER_QQ` 并归档至 `logs/llm_errors.log`（及结构化索引 `logs/llm_errors.jsonl`）。
- **如何新增自然语言互动表情包**：直接编辑 `prompts/lexicon/keyword_stickers.txt` 新增一行 `动作名 | 表情编号 | 给AI看的触发场景说明`，保存即热生效。
