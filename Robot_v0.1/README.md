# 及其猫（暮暮）QQ 聊天机器人 v0.1

基于 **NapCatQQ (OneBot v11)** 与 **Google Gemini API (`google-genai`)** 手写异步 WebSocket 构建的轻量级 QQ 群聊/私聊陪伴机器人，主打「像真人群友一样自然聊天」、严格按群隔离记忆与低 Token 成本运行。

---

## 核心特性

### 1. 拟人化群聊体验
- **多气泡分段连发**：日常回复自动拆成 1~3 条短气泡，按字数模拟打字间隔发送，并去掉单句末尾刻板中文句号。
- **自主潜水 `[PASS]`**：随机插话命中但判断话题不适合插嘴时，模型可静默跳过，消除尬聊感。
- **纯表情包回复 & 64 张情绪图库**：支持只甩表情包不打字；自动扫描 `emojy/`（内置 64 张按场景命名的 Q 版猫娘图），按会话近期冷却防重复。
- **`+1` 复读队形（0 Token）**：检测到 2 位以上不同群友连发相同短句时小概率免费跟风复读。
- **动态插话与热聊追问加速**：平时降频克制、主人发言或连续对话时自动提频（超连聊上限自动降温）；刚回复后的活跃窗口内被追问（含 QQ 引用回复机器人任意气泡）自动切为极速合并与快响应。
- **连发消息合并**：短时间内同一触发者连发的多条消息会合并成一次上下文统一回复，省 Token 且不被打断。

### 2. 多模态理解与联网能力
- **图片与动图识别**：自动转码透明底 PNG/WebP，动态 GIF/WebP 抽取首/中/尾 3 帧横向拼接供模型看懂动图梗；后台看图带 SHA256 哈希缓存（同一表情包永久只识图一次）。
- **实时联网查梗**：支持 `暮暮 /查梗 <词>` 调用 Gemini Google Search Grounding 检索最新网络热梗。
- **0 Token 热梗/谐音词典**：本地按需匹配 `prompts/memes.txt` 与本群 `/学梗` 词条，命中才注入 Prompt。

### 3. 长期记忆与星际公民本地知识库
- **严格按群隔离记忆 (`data/Memory.db`)**：每个群和每个私聊（负数会话 ID）独立存储流水、成员性格、备注与关系，绝不跨群串台。
- **应用层上下文注意力 (`src/context_attention.py`)**：0 Token 五维打分（时间衰减 / 线程亲和 / 话题重叠 / 信息密度 / 主人权重），按场景动态裁剪上下文并按「核心焦点 / 群聊氛围背景」分层注入 Prompt，防多线串台并节省 Token。
- **显式身份识别与自动成长**：区分主人、管理员、群友与 `@` 对象；按持久化消息水位线在后台定期增量提炼群友性格与成员关系。
- **星际公民本地 RAG (`data/Knowledge.db`)**：支持将 `.md` / `.txt` / `.pdf` 攻略放入 `knowledge/`，使用 `gemini-embedding-001` 增量向量化与语义+关键词混合检索。

### 4. 解耦互动工具 & 热修机制
- **自然语言互动工具（Function Calling）**：通过 `src/actions/` 与 `prompts/keyword_stickers.txt` 配置动作规则（如自然语言让暮暮“攻击”某位群友，自动 `@` 对方并发送 24 号表情包）。
- **全运行时热修**：`.env`、人设、总结词、口癖池、热梗词典、互动工具规则和表情包目录修改保存即刻生效，无需重启。
- **单实例保护 & 消息去重**：内置 OS 文件锁（`data/bot.lock`）防止误双开重复回复，并对 `(session_id, message_id)` 做事件去重。

---

## 目录结构

```text
Robot_v0.1/
├── start_robot.bat             # Windows 一键启动脚本（CRLF）
├── requirements.txt            # Python 依赖清单
├── .env.example                # 配置模板（复制为 .env 后填写）
├── prompts/                    # 全部支持热修改（无需重启）
│   ├── persona.md              # 机器人人设与说话风格
│   ├── summary_prompt.md       # /总结 专用提示词
│   ├── catchphrases.txt        # 二次元口癖彩蛋池
│   ├── memes.txt               # 全局热梗/谐音/黑话词典
│   └── keyword_stickers.txt    # AI 自然语言互动表情包工具配置
├── emojy/                      # 本地表情包图库（命名如 01_元气招手_😄.png）
├── knowledge/                  # 星际公民攻略知识库文档（.md/.txt/.pdf）
├── data/                       # 运行时持久化数据（Memory.db、Knowledge.db、bot.lock）
├── logs/                       # 按天轮转运行日志（bot.log，保留 7 天）
└── src/
    ├── main.py                 # OneBot v11 WebSocket 客户端与对话主流程编排
    ├── config.py               # .env 解析、容错保护与热重载
    ├── commands.py             # 普通与管理员斜杠指令路由器
    ├── context_attention.py    # 0 Token 五维上下文注意力打分与动态分层裁剪
    ├── profile_growth.py       # 后台群友性格与关系增量成长服务
    ├── llm.py                  # Gemini 多模态对话、Function Calling、看图与查梗
    ├── memory.py               # SQLite 记忆层（按会话严格隔离）
    ├── knowledge.py            # 本地 RAG 切分、增量索引与混合检索
    ├── onebot_parser.py        # OneBot v11 消息段解析与图片/动图预处理
    ├── content_assets.py       # 表情包目录扫描、口癖池与热梗词典管理
    ├── tools.py                # 冷却、动态插话、话量、连发合并、多气泡拆分
    ├── test_local.py           # 离线单元测试 / 终端模拟群聊 / 假 NapCat 联调
    └── actions/                # 可插拔互动工具包
        ├── base.py             # ActionContext / ActionTool / ActionRegistry
        ├── keyword_sticker.py  # 自然语言 Function Calling 互动表情包工具
        └── repeat_plus_one.py  # 群聊 +1 复读队形工具
```

---

## 快速开始

### 1. 环境准备
- Python **3.9+**（已验证兼容 Python 3.9.13）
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
GEMINI_MODEL=gemini-3.5-flash-lite
ALLOWED_GROUPS=群号1,群号2
ALLOWED_PRIVATE_USERS=你的QQ号
OWNER_QQ=你的QQ号
ADMIN_USERS=你的QQ号
```
> 除 NapCat 连接地址和代理外，其余所有配置修改保存后都会在下一条消息到来时自动热重载。

### 3. 启动与安全停止
- **启动**：双击 `start_robot.bat`（或在 `Robot_v0.1/` 目录执行 `python src/main.py`）。
- **安全停止**：在控制台窗口按 **`Ctrl+C`**，程序会取消待发任务、刷新并关闭 SQLite 数据库后安全退出。

---

## 常用指令一览

> 群聊默认需带前缀 **`暮暮`**（例如 `暮暮 /帮助`，可在 `.env` 的 `COMMAND_PREFIX` 修改），或 `@机器人` 后直接发 `/指令`；私聊支持直接发 `/指令`。

### 普通指令
| 指令 | 说明 |
| :--- | :--- |
| `暮暮 /帮助` | 查看当前会话可用指令菜单 |
| `暮暮 /总结 [数量/时间]` | 总结聊天记录（如 `暮暮 /总结`、`暮暮 /总结 100`、`暮暮 /总结 今天`、`暮暮 /总结 6h`） |
| `暮暮 /查攻略 <问题>` | 检索 `knowledge/` 中的星际公民攻略并回答 |
| `暮暮 /查梗 <词>` | 联网检索最新网络热梗/热点并用人设解释 |
| `暮暮 /学梗 <词> <含义> [触发]` | 教本群专属新梗（末尾加 `触发` 表示出现该词自动接话） |
| `暮暮 /看梗` | 查看本会话与全局热梗词典 |
| `暮暮 /记住 [@群友] <备注>` | 记录指定成员（不 `@` 默认自己）的长期备注 |
| `暮暮 /关系 @A @B <描述>` | 记录两位群友之间的关系（群聊专用） |
| `暮暮 /看档案` | 查看本会话已记录的成员性格、备注与关系 |

### 管理员指令（`OWNER_QQ` 与 `ADMIN_USERS` 可用）
| 指令 | 说明 |
| :--- | :--- |
| `暮暮 /状态` | 查看模型、缓存命中、互动工具、本群动态插话倍率与冷却状态 |
| `暮暮 /静音` / `暮暮 /恢复` | 暂停或恢复机器人在当前会话的回复 |
| `暮暮 /清空上下文` | 清空当前会话聊天流水（保留长期印象与识图缓存） |
| `暮暮 /忘记 [@群友]` | 清除指定成员的性格与备注档案 |
| `暮暮 /忘关系 @A @B` | 清除两位成员的关系记录 |
| `暮暮 /忘梗 <关键词>` | 删除本会话通过 `/学梗` 添加的词条 |
| `暮暮 /提炼档案` | 手动触发一次增量性格与关系提炼 |
| `暮暮 /更新知识库` | 重新扫描 `knowledge/` 目录并增量更新向量索引 |

---

## 本地测试与调试

在 `Robot_v0.1/` 目录下运行：

```bash
# 1. 运行全部 10 项离线单元测试（无需 API Key、无需 NapCat）
python src/test_local.py unit

# 2. 终端模拟群聊（需配置 GEMINI_API_KEY，可测试人设、本地图片识别与 /总结）
python src/test_local.py chat

# 3. 启动本地假 NapCat 服务器（配合另一个终端运行 python src/main.py 做端到端联调）
python src/test_local.py mock-napcat 100001
```

---

## 常见问题

- **提示「检测到已有另一个实例正在运行」**：说明已有机器人窗口在运行，系统自动阻止双开以防重复回复；如需重启，请先在旧窗口按 `Ctrl+C` 退出后再启动。
- **如何排查运行问题**：查看 `logs/bot.log`（自动按天轮转，保留最近 7 天）。
- **如何新增自然语言互动表情包**：直接编辑 `prompts/keyword_stickers.txt` 新增一行 `动作名 | 表情编号 | 给AI看的触发场景说明`，保存即热生效。
