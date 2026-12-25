# GeminiChatRobot · 及其猫（暮暮） `v0.4.3`

基于 **Google Gemini API (`google-genai`)** 与 **MUAI 生命实例架构** 构建的多平台轻量级聊天陪伴机器人（当前内置 **NapCatQQ OneBot v11** 外设，后续可无痛扩展 B 站 / 微信 / Discord / Telegram），主打「像真人群友一样自然聊天、有独立情绪与长期成长」、严格按群隔离记忆与低 Token 成本运行。

---

## 核心特性

### 1. MUAI 生命实例与拟人陪伴（v0.4.0 新增）
- **蓝图与生命实例分离**：人设蓝图（`personas/<name>/persona.md`）与运行期实例（`instances/<instance_id>/`）严格解耦；支持内存试聊预览与 SHA-256 只读封存校验（`id_snapshot.md`），确保人格底色稳定不漂移。
- **全局单一状态机 (`core/persona/state.py`)**：纯本地 0 Token 物理启发情绪/精力引擎，内置单群与全局 20 分钟时间窗双限幅、路过围观不耗精力、低电量 5–15 分钟概率静默休整、2 小时半衰期回弹、P1–P7 张力短句合成与动静分离对话模板。
- **可培养兴趣、夜间反思、周度漂移与自我知识库后台循环**：四大长期学习模块已接入后台定时巡检（全支持 `.env` 热开关），仅读取脱敏群聊素材；自省/学习提问 0 Token 注入真实数据（日记仅主人私聊可见，群聊仅共享兴趣与笔记），并区分「提问模式 / 闲聊模式」自动屏蔽正经提问时的随机口癖。
- **友军机器人互聊熔断 (`BOT_PEER_USERS`)**：支持配置群内其他机器人 QQ，最多连续互聊 2 轮、每轮强制间隔 8–15s，超限自动进入 4 分钟互聊冷却，杜绝无限刷屏。
- **主动日常分享 (`core/persona/lifecycle.py`)**：内置 7 项本地硬门禁、防打扰退避、素材去重与异常零脏写保护。
- **实例自我知识库与快照回滚 (`core/knowledge/maintainer.py`)**：遵循 `prepare → validate → commit` 原子写入与可信度防越权，支持 zip 快照回滚。

### 2. 拟人化群聊体验
- **多气泡分段连发**：日常回复自动拆成 1~3 条短气泡，按字数模拟打字间隔发送，并去掉单句末尾刻板中文句号。
- **自主潜水 `[PASS]`**：随机插话命中但判断话题不适合插嘴时，模型可静默跳过，消除尬聊感。
- **纯表情包回复 & 71 张情绪图库**：支持只甩表情包不打字；自动扫描 `stickers/`（内置 71 张按场景命名的 Q 版猫娘图），按会话近期冷却防重复。
- **`+1` 复读队形（0 Token）**：检测到 2 位以上不同群友连发相同短句时小概率免费跟风复读。
- **动态插话、注意力关键词唤醒与热聊追问加速**：平时降频克制、主人/连续对话自动提频，并由 `prompts/lexicon/attention_keywords.txt` 与话头延续度实现 0 Token 注意力唤醒；刚回复后的活跃窗口内被追问自动切为极速合并与快响应。
- **连发消息合并**：短时间内同一触发者连发的多条消息会合并成一次上下文统一回复，省 Token 且不被打断。

### 3. 多模态理解与联网能力
- **图片与动图识别**：自动转码透明底 PNG/WebP，动态 GIF/WebP 抽取首/中/尾 3 帧横向拼接供模型看懂动图梗；后台看图带 SHA256 哈希缓存（同一表情包永久只识图一次）。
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
├── pyproject.toml              # 工程配置（动态版本同步自 docs/CHANGELOG.md）
├── requirements.txt            # Python 依赖清单
├── .env.example                # 配置模板（复制为 .env 后填写）
├── personas/                   # 纯声明式人设蓝图（不随运行期改写）
│   └── jiqimao/persona.md
├── instances/                  # 运行期生命实例（默认加入 .gitignore）
│   └── jiqimao_main/           # 含 id_snapshot.md、memory.db、knowledge/、snapshots/
├── prompts/                    # 全部支持热修改（按用途分层）
│   ├── chat/                   # 对话层模板（llm_prompts.md、dialogue_cue_template.md）
│   ├── background/             # 后台任务提示词（summary / interest / reflection / drift_check / proactive / knowledge）
│   ├── lexicon/                # 词典与规则（attention_keywords / catchphrases / keyword_stickers / memes）
│   └── skills/                 # 可插拔技能提示词（star_citizen_guide.md、video_watcher.md）
├── stickers/                   # 本地表情包图库（命名如 01_元气招手_😄.png）
├── knowledge/                  # 共享攻略知识库文档（.md/.txt/.pdf）
├── runtime/                    # 运行时锁与共享向量索引（bot.lock、knowledge.db）
├── logs/                       # 运行日志（bot.log 按天轮转；llm_errors.log / .jsonl 独立归档报错）
├── tools/                      # 本地调试 CLI（dev_cli.py：模拟群聊 / 假 NapCat 联调）
├── tests/                      # 模块化离线单元测试与端到端联调套件（71 用例，兼容 unittest / pytest）
└── src/                        # 「大脑 (core) + 外设 (adapters) + 技能 (skills) + 工具 (actions)」解耦架构
    ├── main.py                 # 启动入口：单实例锁 + 组装 BotBrain + 启动所选外设
    ├── core/                   # 【大脑】全平台通用（零平台协议依赖）
    │   ├── brain.py            # 大脑总控 BotBrain：统一消息事件处理与思考/回复编排
    │   ├── config.py           # .env 解析、容错保护与热重载
    │   ├── identifiers.py      # 跨平台命名空间 ID 规范化（qq:group:* / qq:dm:* / qq:user:*）
    │   ├── protocol.py         # 跨平台统一消息模型 (IncomingMessage) 与外设抽象接口 (PlatformAdapter)
    │   ├── llm.py              # Gemini 多模态对话、Function Calling、看图与查梗
    │   ├── llm_error_reporter.py # LLM 报错诊断分类、Key 脱敏、logs 归档与主人私聊告警
    │   ├── context_attention.py # 0 Token 五维上下文注意力分层 + 关键词唤醒
    │   ├── owner_memory.py     # 主人全局深层记忆提炼与隐私分级跨群同步
    │   ├── profile_growth.py   # 后台成员性格与关系增量成长服务
    │   ├── pacing.py           # 冷却、动态插话、话量、连发合并、多气泡拆分
    │   ├── content_assets.py   # 表情包目录扫描、口癖池与热梗词典管理
    │   ├── prompt_templates.py # 分段式 Markdown 提示词模板热读取器
    │   ├── changelog_tool.py   # 版本更新日志热读、动态版本号与 CLI/Git 同步工具
    │   ├── commands.py         # 平台无关斜杠指令路由器
    │   ├── media.py            # 时间格式化、图片透明底转码与动图抽帧拼接
    │   ├── persona/            # MUAI 人格演化层（instance_manager / state / interests / reflection / lifecycle）
    │   ├── memory/             # 模块化 SQLite 记忆层（store / database / migrations / message / profile / asset / owner / interest / timeline）
    │   └── knowledge/          # 通用本地 RAG 检索引擎与实例自我知识库维护（store / maintainer）
    ├── skills/                 # 【可插拔领域技能】
    │   ├── base.py             # BaseSkill / SkillRegistry / SkillPromptInjection
    │   ├── star_citizen_guide/ # 星际公民本地 RAG 攻略技能
    │   └── video_watcher/      # 视频观察技能契约（Phase 6 预留）
    ├── adapters/               # 【外设】只负责平台协议收发
    │   ├── base.py             # 外设基类导出与新平台接入说明
    │   ├── napcat.py           # QQ NapCat OneBot v11 WebSocket 外设适配器
    │   └── napcat_parser.py    # QQ OneBot v11 Array/CQ 码消息解析
    └── actions/                # 【可插拔互动工具包】
        ├── base.py             # ActionContext / ActionTool / ActionRegistry
        ├── keyword_sticker.py  # 自然语言 Function Calling 互动表情包工具
        ├── repeat_plus_one.py  # 群聊 +1 复读队形工具
        └── bili_search.py      # B 站检索动作工具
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
GEMINI_API_KEY=你的_Gemini_API_Key
GEMINI_MODEL=gemini-helium
GEMINI_THINKING_LEVEL=low
GEMINI_BG_THINKING_LEVEL=medium
ALLOWED_GROUPS=群号1,群号2
ALLOWED_PRIVATE_USERS=你的QQ号
OWNER_QQ=你的QQ号
ADMIN_USERS=你的QQ号
```
> 除 NapCat 连接地址和代理外，其余所有配置修改保存后都会在下一条消息到来时自动热重载。

### 3. 启动与安全停止
- **启动**：双击 `start.bat`（或在 `ChatRobot/` 目录执行 `python src/main.py`）。
- **安全停止**：在控制台窗口按 **`Ctrl+C`**，程序会取消待发任务、刷新并关闭 SQLite 数据库后安全退出。

---

## 常用指令一览

> 群聊默认需带前缀 **`暮暮`**（例如 `暮暮 /帮助`，可在 `.env` 的 `COMMAND_PREFIX` 修改），或 `@机器人` 后直接发 `/指令`；私聊支持直接发 `/指令`。

### 普通指令
| 指令 | 说明 |
| :--- | :--- |
| `暮暮 /帮助` | 查看当前会话可用指令菜单 |
| `暮暮 /更新日志 [条数]` | 查看机器人近期版本更新内容（也可直接问「暮暮你最近更新了什么」） |
| `暮暮 /总结 [数量/时间]` | 总结聊天记录（如 `暮暮 /总结`、`暮暮 /总结 100`、`暮暮 /总结 今天`、`暮暮 /总结 6h`） |
| `暮暮 /查攻略 <问题>` | 检索 `knowledge/` 中的星际公民攻略并回答 |
| `暮暮 /搜索 <问题>` | 联网搜索最新信息或网络热梗并用人设口吻回答（兼容 `/查梗`、`/搜`、`/联网查`） |
| `暮暮 /学梗 <词> <含义> [触发]` | 教本群专属新梗（末尾加 `触发` 表示出现该词自动接话） |
| `暮暮 /看梗` | 查看本会话与全局热梗词典 |
| `暮暮 /记住 [@群友] <备注>` | 记录指定成员（不 `@` 默认自己）的长期备注 |
| `暮暮 /关系 @A @B <描述>` | 记录两位群友之间的关系（群聊专用） |
| `暮暮 /看档案` | 查看本会话已记录的成员性格、备注与关系 |

### 管理员指令（`OWNER_QQ` 与 `ADMIN_USERS` 可用）
| 指令 | 说明 |
| :--- | :--- |
| `暮暮 /状态` | 查看精简版 7 项核心指标（版本/模型/当前情绪/本会话记录/累计回复/识图缓存/插话概率） |
| `暮暮 /详细状态` | 查看完整运行诊断（含 MUAI 状态机、兴趣、反思、报错监控与冷却明细，群聊自动做隐私隔离） |
| `暮暮 /猫薄荷` | 快速回满精力与社交电量、提振心情并立即解除低电量休整期（兼容 `/恢复精力`、`/回血`） |
| `暮暮 /静音` / `暮暮 /恢复` | 暂停或恢复机器人在当前会话的回复 |
| `暮暮 /清空上下文` | 清空当前会话聊天流水（保留长期印象与识图缓存） |
| `暮暮 /忘记 [@群友]` | 清除指定成员的性格与备注档案 |
| `暮暮 /忘关系 @A @B` | 清除两位成员的关系记录 |
| `暮暮 /忘梗 <关键词>` | 删除本会话通过 `/学梗` 添加的词条 |
| `暮暮 /提炼档案` | 手动触发一次增量性格与关系提炼 |
| `暮暮 /更新知识库` | 重新扫描 `knowledge/` 目录并增量更新向量索引 |
| `暮暮 /记更新 <主题> \| <要点1> ; <要点2>` | 直接录入一条新版本更新记录到 `docs/CHANGELOG.md`（自动递增版本并热生效） |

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
- **如何排查运行问题**：常规流水查看 `logs/bot.log`（按天轮转保留 7 天）；模型调用报错会自动通过 QQ 私聊通知 `OWNER_QQ`，并将完整诊断分类与脱敏堆栈归档至 `logs/llm_errors.log`（及结构化索引 `logs/llm_errors.jsonl`）。
- **如何新增自然语言互动表情包**：直接编辑 `prompts/lexicon/keyword_stickers.txt` 新增一行 `动作名 | 表情编号 | 给AI看的触发场景说明`，保存即热生效。
