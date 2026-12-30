# MUAI · 暮暮（机器人本体）

> **MUAI（Multi-platform Unified Agent Interface）** — 单一生命体跨平台陪伴机器人本体（当前基线：**v0.7.0 · schema v8**）

[![Version](https://img.shields.io/badge/dynamic/regex?url=https%3A%2F%2Fraw.githubusercontent.com%2FYulino05%2FGeminiChatRobot%2Fmain%2Fdocs%2FUPDATELOG.md&search=%23%23%20(v%5B0-9%5D%2B%5C.%5B0-9%5D%2B%5C.%5B0-9%5D%2B)&replace=%241&label=version&color=blue)](../docs/UPDATELOG.md)
[![Python](https://img.shields.io/badge/python-3.13%2B-3776AB)](./pyproject.toml)

基于 **Python 3.13+** 与双轨模型网关（默认 **Google Gemini `google-genai 3.x`**，可选 **OpenAI-compatible** 兼容端点）构建的轻量级跨平台陪伴机器人。内置 **NapCatQQ OneBot v11** 与 **B 站评论区外设**，主打「自然活人感、双尺度情绪与作息节律、结构性隐私隔离、低 Token 成本长跑与本地无黑框常驻运维」。

---

## 核心特性

### 1. 生命实例、双尺度状态机与隐私膜
- **蓝图与只读实例封存**：人设蓝图（`personas/<name>/persona.md`）与运行期实例（`instances/<instance_id>/`）解耦；支持内存试聊与 SHA-256 只读封存校验（`id_snapshot.md`），改人设后经 `tools/reseal_persona.py` 无损重封存（自定义指南见 [docs/PERSONA_AND_PROMPTS_GUIDE.md](../docs/PERSONA_AND_PROMPTS_GUIDE.md)）。
- **快慢双尺度情绪 + 施密特迟滞（`core/persona/state.py`）**：唯一 `dual_scale` 内核维护快情绪 `mood_fast` 与慢心境 `mood_slow`，经施密特迟滞双阈值与最小休眠时长驱动中文四档 `activity_mode`（`活跃` / `摸鱼` / `犯困` / `休眠`）；叠加 0 Token 饱食度懒衰减（`/投喂` 与 `FeedBotAction`）、P1–P7 张力短句与纯内存跨会话注意力 `GlobalAttentionTracker`。
- **结构性单向隐私膜（`core/memory/privacy_membrane.py`）**：按 `ChannelProfile` 裁剪读取边界；公开渠道（`PUBLIC_READONLY`）对所有私域表执行零查询、零注入，并自动跳过斜杠指令、动作工具与拆泡；公域脱敏经历可单向回流 `self_timeline`。
- **SQLite schema v8 与活体记忆底座**：`migrations.py` 统一管理有序增量迁移（升级前强制 `sqlite3.Connection.backup()` 备份至 `backups/`，高版本库拒启）；已落地 `memory_candidates`、`deep_memories`、`prospective_notes`、`relation_state`（0 LLM 确定性更新、公域禁写）、`memory_tombstones`（墓碑永不复活）与 P1 休眠期单条小事务分批巩固（`sleep_consolidation`）。

### 2. 拟人化群聊与 0 Token 省电门控
- **三态动态监听窗口（`core/listening_window.py`）**：群聊在 `DORMANT`（静默省电 + 默认 35 条纯文本微缓存）/ `RANDOM_WINDOW`（随机窥屏 `90~180s`）/ `ACTIVE_DIRECT`（直呼 5 分钟常驻）间切换，按活力因子与占空比上限自动反推开窗概率（支持 `ENABLE_WINDOWED_LISTENING` 热开关）。
- **动静分离前缀缓存与原生多轮**：固定前缀（`system_instruction`）严禁混入实时时间/水位以最大化前缀缓存命中；采用纯时间序 `chronological` 上下文、原生 `user/model` 多轮、按需设定库（`persona_lore.txt`）与 0 Token 起手词/句尾反重复引擎。
- **拟人节奏与互动工具**：连发防抖合并、多气泡拆分连发、自然插话 `[PASS]` 沉默、`+1` 复读队形、14 个日常情绪桶 + 3 个 `_` 前缀规则触发桶图库（`stickers/`）、友军机器人互聊轮数熔断（`BOT_PEER_USERS`），以及 `actions/` Function Calling 工具（投喂、互动表情包、按需只读记忆召回、B 站搜索）。

### 3. 主动陪伴、长期学习与多模态能力
- **主动日常分享（`core/persona/lifecycle.py`）**：7 项本地 0 Token 硬门禁 + 代码层 `hook_quality == "strong"` 二次复核 + 被忽略指数退避 + 低饱食度不限饭点饥饿素材；已接入 `outbound_intents` 发送前原子预占与启动 `pending -> aborted` 崩溃恢复（明确失败保留 P0-1 重试能力，发送后崩溃绝不重发）。
- **四大后台演化循环（`core/learning_scheduler.py`）**：兴趣演化与 7 天衰减（高分兴趣并入 0 Token 唤醒词）、每日夜间反思（慢语义校准）、7 天周度人设漂移检查（只读告警）、自我知识库维护（`prepare → validate → commit` 原子写入 + zip 快照回滚）。
- **多模态与知识检索**：透明底图转码、动图首/中/尾 3 帧拼接、`thinking_level="minimal"` 静默识图与哈希缓存；实时 Google Search 联网搜索；`runtime/knowledge.db` 本地攻略 RAG 向量检索。

### 4. 双轨模型网关、B 站单轨风控与本地常驻运维
- **双轨模型网关与可观测性**：默认 `gemini` 原生通道（支持双档 `thinking_level` 与原生 Structured Outputs），可选 `openai_compat` 兼容通道；后台失败静默降级零脏写；三分流日志（`bot.log` / `error.log` / `http.log`）、`LLMErrorReporter` 脱敏告警、默认关闭的 `TokenLedger` 与脱敏遥测/D2 热评采集。
- **B 站视频阅读与评论区外设**：两段式视频理解（先客观汇总写入 `media_cache`，再交 `BotBrain` 主观评价，支持可选 Tier 2 `ffmpeg` 关键帧拼图与低频只读自主刷 B 站）；评论区外设采用 `bilibili:thread:{opaque_key}` 隔离、唯一核心 `reduce_risk_state` + `scope_runtime_state` 风控（412 熔断跨重启拦截）、0 Token 引战下限、实弹强制人工审批队列与缺失仓库 fail-closed。
- **Local Alpha 常驻运维（`tools/muai_*` & `tools/alpha_panel/`）**：独立进程 `muai_supervisor.py` 提供防双开、10 秒优雅退出、崩溃退避与 `FAILED` 人工恢复门禁，配合无黑框启动器 `muai_launcher.py`、Windows 计划任务托管、统一 IPC/CLI/MCP 薄客户端及纯离线本机控制面板 `alpha_panel`（仅绑 `127.0.0.1` + CSRF 校验，严禁直连业务 SQLite）。

---

## 目录骨架

> 详细模块清单与主线程/并发执行关系见 **[docs/ARCHITECTURE_AND_FEATURES.md](../docs/ARCHITECTURE_AND_FEATURES.md)**。

```text
ChatRobot/
├── start.bat                   # 单独启动机器人本体（终端模式）
├── pyproject.toml / requirements.txt
├── .env.example                # 多级模块分类配置模板（复制为 .env 后填写）
├── personas/                   # 纯声明式人设蓝图（如 personas/mumu/persona.md）
├── instances/                  # 运行期实例（默认 .gitignore，含只读 id_snapshot.md 与 memory.db）
├── prompts/                    # 全热修提示词（chat/、background/、lexicon/、skills/）
├── stickers/                   # 表情包分桶图库（14 日常桶 + 3 规则桶）
├── knowledge/                  # 外部领域攻略文档（.md/.txt/.pdf）
├── runtime/                    # 运行锁、凭证、共享向量库、遥测/数据集（默认关闭）
├── logs/                       # 三分流按天轮转日志（bot.log / error.log / http.log / llm_errors.log）
├── tools/                      # 常驻运维（muai_supervisor / alpha_panel / muai_ctl / muai_mcp_bridge）与开发工具
├── tests/                      # 模块化离线测试套件（475 项，100% 离线，支持 unittest / pytest）
└── src/                        # 四层单向解耦源码
    ├── main.py                 # 入口：三分流日志 + 单实例锁 + --control-stdio + 装配启动
    ├── core/                   # 【大脑】brain / pipeline / persona / memory(v8) / simulation / llm_providers / commands / knowledge
    ├── integrations/           # 【协议层】onebot_v11 / napcat / bilibili（零 core 依赖）
    ├── adapters/               # 【外设层】common 通用基础设施 / qq / bilibili
    ├── skills/                 # 【技能层】star_citizen_guide / video_watcher
    └── actions/                # 【动作层】feed_bot / keyword_sticker / memory_recall / repeat_plus_one / bili_search
```

---

## 快速开始

### 1. 环境准备
- Python **3.13+**（依赖 `google-genai>=3.0.0`）
- 已启用 **OneBot v11 正向 WebSocket Server**（默认 `ws://127.0.0.1:3001`）的 NapCatQQ
- 有效的 `GEMINI_API_KEY`（或切换 `LLM_PROVIDER=openai_compat` 并填写兼容端点）

```bash
pip install -r requirements.txt
```

### 2. 配置 `.env` 与封存实例
复制 `.env.example` 为 `.env` 并填写核心配置（除第 1 节连接与代理外，其余参数保存即热重载）：
```env
NAPCAT_WS_URL=ws://127.0.0.1:3001
GEMINI_API_KEY=你的_Gemini_API_Key
GEMINI_MODEL=gemini-helium
ALLOWED_GROUPS=群号1,群号2
ALLOWED_PRIVATE_USERS=你的QQ号
OWNER_QQ=你的QQ号
ADMIN_USERS=你的QQ号
```

首次启动或修改 `personas/mumu/persona.md` 后，运行无损封存脚本刷新只读快照（首次启动自动建库，表结构见 [docs/DATABASE_SCHEMA.md](../docs/DATABASE_SCHEMA.md)）：
```bash
python tools/reseal_persona.py --dry-run
python tools/reseal_persona.py
```

### 3. 启动与运维
- **无黑框后台常驻（推荐）**：使用仓库根目录 `start_alpha.bat` / `stop_alpha.bat`，或通过 CLI 管理：
  ```bash
  python tools/muai_ctl.py status
  python tools/muai_ctl.py restart
  python -m tools.alpha_panel
  ```
- **经典终端启动**：双击 `start.bat` 或执行 `python src/main.py`，按 `Ctrl+C` 安全停机。
- **B 站小号登录（可选）**：运行 `python tools/bili_login.py` 扫码写入 `runtime/bili_credentials.json`。

---

## 常用指令一览

> 群聊默认需带前缀 **`暮暮`**（如 `暮暮 /帮助`，可在 `.env` 修改 `COMMAND_PREFIX`），或 `@机器人` 后发 `/指令`；私聊可直接发 `/指令`。公开渠道自动跳过所有指令。

### 普通指令
| 指令 | 说明 |
| :--- | :--- |
| `暮暮 /帮助` | 查看当前会话可用指令菜单 |
| `暮暮 /投喂 <食物>` | 0 Token 更新全局饱食度并获得人设短反馈（兼容 `/喂食`、`/feed`） |
| `暮暮 /看视频 <BV/链接>` | 读取并客观总结 B 站视频（优先命中 `media_cache` 缓存） |
| `暮暮 /搜B站 <关键词>` | 只读搜索 B 站视频并返回前 5 条链接 |
| `暮暮 /更新日志 [条数]` | 查看近期版本更新内容 |
| `暮暮 /总结 [数量/时间]` | 总结聊天记录（如 `/总结 100`、`/总结 今天`、`/总结 6h`） |
| `暮暮 /查攻略 <问题>` | 检索 `knowledge/` 中的攻略向量库并回答 |
| `暮暮 /搜索 <问题>` | 实时联网搜索并用人设口吻回答（兼容 `/查梗`、`/搜`、`/联网查`） |
| `暮暮 /看梗` | 查看本会话与全局热梗词典 |

### 管理员指令（`OWNER_QQ` 与 `ADMIN_USERS`）
| 指令 | 说明 |
| :--- | :--- |
| `暮暮 /状态` / `/详细状态` | 查看精简状态或完整运行诊断（含双尺度情绪/精力/饱食度/监听窗口/报错监控，群聊自动脱敏） |
| `暮暮 /猫薄荷` | 回满精力与社交电量并解除低电量休整（兼容 `/恢复精力`、`/回血`） |
| `暮暮 /静音` / `/恢复` / `/清空上下文` | 静音会话、恢复回复或清空短期聊天流水 |
| `暮暮 /学梗` / `/记住` / `/关系` / `/看档案` / `/忘记` / `/忘关系` / `/忘梗` / `/提炼档案` | 管理本群热梗、成员备注、群友关系与性格档案 |
| `暮暮 /加群` / `/删群` / `/加私聊` / `/删私聊` / `/加友军` / `/删友军` / `/看白名单` | 热修改白名单并原子写回 `.env` |
| `暮暮 /B站状态` / `/B站演练模式 <开\|关>` / `/B站只读` / `/B站恢复` / `/B站刷一下` | 查看 B 站风控状态、切换演练模式、手动熔断/恢复或触发自主只读浏览 |
| `暮暮 /B站待审` / `/B站通过 <ID>` / `/B站拒绝 <ID>` | 审批 B 站实弹待发评论队列（同一 ID 最多发送一次，带 TTL 与熔断复核） |
| `暮暮 /加演练模式B站视频` / `/删演练模式B站视频` / `/加B站用户` / `/删B站用户` | 动态维护 B 站视频与用户白名单 |
| `暮暮 /更新知识库` / `/记更新 <主题> \| <要点1> ; <要点2>` | 增量更新攻略向量索引或追加版本更新日志 |

### 主人深层记忆指令（仅 `OWNER_QQ`）
| 指令 | 说明 |
| :--- | :--- |
| `暮暮 /记主人 [私密] <内容>` | 写入主人全局深层记忆（加 `私密` 严格仅限私聊） |
| `暮暮 /看主人记忆` / `/忘主人记忆 <ID或关键词>` / `/同步主人记忆` | 查看（群内自动隐藏 `[仅私聊]`）、删除或立即提炼主人记忆 |

---

## 本地测试、验收与调试

在 `ChatRobot/` 目录下运行（全部 100% 离线，不访问真实网络/LLM/生产库）：

```bash
# 1. 统一离线验收门禁（增量 ruff + ruff format + mypy + 全量 475 项单测）
python tools/verify_offline.py

# 2. 全量或定向单元测试
python -m unittest discover -s tests -v
python tools/dev_cli.py unit test_memory.py

# 3. 自助排错、仿真与离线回放
python tools/dev_cli.py inspect-prompt       # 透视拼装后的 Prompt 结构
python tools/simulate_state.py --dry-run     # 离线状态机昼夜仿真
python tools/eval_replay.py --dry-run        # 离线评测回放与体积统计
python tools/muai_alpha_drill.py             # Local Alpha 常驻运维全链路演练
python tools/dev_cli.py chat                 # 终端模拟聊天（需 API Key）
```

---

## 常见问题

- **提示「检测到已有另一个实例正在运行」**：内置 `runtime/bot.lock` 防双开锁生效；先关闭旧窗口（或执行 `stop_alpha.bat`）再启动。
- **如何排查运行问题**：常规业务看 `logs/bot.log`（7 天），异常堆栈看 `logs/error.log`（14 天），底层 HTTP/SDK 请求看 `logs/http.log`（3 天）；模型报错会自动脱敏私聊 `OWNER_QQ` 并归档至 `logs/llm_errors.log`。
- **如何新增自然语言互动表情包**：直接编辑 `prompts/lexicon/keyword_stickers.txt` 新增一行 `动作名 | 表情编号 | 触发场景说明`，保存即热生效。
