# MUAI · 暮暮（机器人本体）

> **MUAI（Multi-platform Unified Agent Interface）** — 单一生命体跨平台陪伴机器人本体（当前架构基线：**v0.8.0.1 · schema v10**）

[![Version](https://img.shields.io/badge/dynamic/regex?url=https%3A%2F%2Fraw.githubusercontent.com%2FYulino05%2FGeminiChatRobot%2Fmain%2Fdocs%2FUPDATELOG.md&search=%23%23%20(v%5B0-9%5D%2B%5C.%5B0-9%5D%2B%5C.%5B0-9%5D%2B(%3F%3A%5C.%5B0-9%5D%2B)%3F)&replace=%241&label=version&color=blue)](../docs/UPDATELOG.md)
[![Python](https://img.shields.io/badge/python-3.13%2B-3776AB)](./pyproject.toml)

基于 **Python 3.13+**、内核四段单向认知管线（`core/cognition/`）与供应商无关 `ProviderRouter`（默认 **Google Gemini `google-genai 3.x`**，支持显式 `LLM_FALLBACK_PROVIDER` 切至 **OpenAI-compatible** 兼容端点）构建的轻量级跨平台陪伴机器人。内置 **NapCatQQ OneBot v11** 与 **B 站评论区外设**，主打「自然活人感、双尺度情绪与作息节律、结构性隐私隔离与双道公域门禁、低 Token 成本长跑与本地无黑框常驻运维」。

---

## 核心特性

### 1. 生命实例、四段认知管线、双尺度状态机与双道公域门禁
- **蓝图与只读实例封存**：人设蓝图（`personas/<name>/persona.md`）与运行期实例（`instances/<instance_id>/`）解耦；支持内存试聊与 SHA-256 只读封存校验（`id_snapshot.md`），改人设后经 `tools/reseal_persona.py` 无损重封存（初次部署与自定义指南见 [docs/guides/](../docs/guides/)）。
- **四段单向认知管线、单轮决策追踪与组合根解耦（`core/pipeline/*` · `core/cognition/` · `core/protocol.py` · `core/wiring.py` · `core/config_schema.py`）**：`ReplyPipeline`（`core/pipeline/orchestrator.py`，旧路径 `core/reply_pipeline.py` 留兼容壳且 `src/` 禁导）通过窄依赖 `PipelineDeps` 与每轮私有 `TurnScratch` 固定按「① 深层只读 `PerceptionFrame` → ② 不可变 `CognitionSnapshot` → ③ 纯函数 `ExpressionPlanner` 产出不可变 `ExpressionPlan`（Gate 1）→ ④ 执行期二次公域门禁（Gate 2）+ `ModelGateway` / `ProviderRouter` + `PublishGate`」单向推进；`core/pipeline/turn_trace.py` 提供默认关闭、零内容、只写不读的纯内存单轮决策追踪（`ENABLE_TURN_TRACE=false`、`TURN_TRACE_MAX_ITEMS=50`）；适配器仅依赖窄接口 `AdapterHostPort` / `DesktopBridgePorts`（零 `core.brain` 导入），全量组件由 `core/wiring.py` (`build_brain_components()`) 统一装配，`.env` 配置解析由 `core/config_schema.py` 表驱动统一管理。
- **快慢双尺度情绪 + 施密特迟滞 + 主人私聊 8 维情绪味道层（`core/persona/state.py` · `affect_flavors.py`）**：唯一 `dual_scale` 内核维护快情绪 `mood_fast` 与慢心境 `mood_slow`，经施密特迟滞双阈值与最小休眠时长驱动中文四档 `activity_mode`（`活跃` / `摸鱼` / `犯困` / `休眠`）；在主人私聊叠加 8 维正负双极拟真人类情绪味道层（3 条声明式表驱动阶段链 + 单链互斥 + 习惯化 + 告别闭合 + 停机/OS 休眠离线空白只读护栏 + 1–6 句弹性篇幅 + 拆泡缩放/中度生气单泡直出 + 表情包桶偏置），群聊与公域物理隔离零读写；配合 0 Token 饱食度懒衰减、P1–P7 张力短句与纯内存跨会话注意力 `GlobalAttentionTracker`。
- **结构性单向隐私膜、双道公域门禁与安全治理（`core/memory/privacy_membrane.py` · `core/cognition/stages.py` · `core/execution_guard.py` · `core/network_guard.py` · `integrations/common/url_safety.py`）**：公开渠道（`PUBLIC_READONLY`）对所有私域表与 `affect_flavors_json` 执行零查询、零注入，自动跳过斜杠指令、工具、自动联网搜索与拆泡，且永不自动抬升 `thinking_level`；Gate 1 + Gate 2 双道守卫私域情绪与思考档位；`ExecutionGuard` 对全部 AI Function Calling 工具实施 8 步能力/强 Schema/目标白名单与 `outbound_intents` 副作用门禁；双层单向合规 SSRF 防护在 `connect_tcp()` 层钉死已校验公网 IP 封堵 DNS Rebinding 与无界重定向；外部不可信文本统一包装为防注入引用块进入动态上下文，绝不污染 `fixed_system_prefix`。
- **场景自适应思考与 0-Token 自动联网搜索（`core/cognition/expression.py` · `core/auto_web_search.py`）**：`ENABLE_ADAPTIVE_THINKING=true` 时仅在基准档为 `low` 且非公域下，对主人私聊/直呼提问/情绪波动期单向抬升至 `medium`（尊重显式高档与 `minimal`）；`ENABLE_AUTO_WEB_SEARCH`（默认 `false` 保守关闭）支持 0-Token 规则触发联网事实检索，带单会话冷却/日配额、公域 fail-closed 与纯 `openai_compat` 通道 0 请求静默降级。
- **SQLite schema v10 与活体记忆底座**：`migrations.py` 统一管理 v5→v10 有序增量迁移（升级前统一经 `core/path_policy.py` 与 `sqlite3.Connection.backup()` 备份至 `backups/`，高版本库拒启）；v10 仅向 `global_state` 幂等增列窄字段 `affect_flavors_json TEXT NOT NULL DEFAULT '{}'`，窄字段原子更新绝不覆写其他水位列或 `updated_at`，并保留活体记忆五表、独立 Token 预算表与通用窄 JSON 调度运行态表。

### 2. 拟人化群聊与 0 Token 省电门控
- **三态动态监听窗口（`core/listening_window.py`）**：群聊在 `DORMANT`（静默省电 + 默认 35 条纯文本微缓存）/ `RANDOM_WINDOW`（随机窥屏 `90~180s`）/ `ACTIVE_DIRECT`（直呼 5 分钟常驻）间切换，按活力因子与占空比上限自动反推开窗概率（支持 `ENABLE_WINDOWED_LISTENING` 热开关）。
- **动静分离前缀缓存与原生多轮**：固定前缀（`system_instruction`）严禁混入实时时间/水位以最大化前缀缓存命中；采用纯时间序 `chronological` 上下文、原生 `user/model` 多轮、按需设定库（`persona_lore.txt`）与 0 Token 起手词/句尾反重复引擎。
- **拟人节奏与互动工具**：连发防抖合并、多气泡拆分连发、自然插话 `[PASS]` 沉默、`+1` 复读队形、14 个日常情绪桶 + 3 个 `_` 前缀规则触发桶图库（`stickers/`）、友军机器人互聊轮数熔断（`BOT_PEER_USERS`），以及 `actions/` Function Calling 工具（投喂、互动表情包、按需只读记忆召回、B 站搜索）。

### 3. 主动陪伴、长期学习与多模态能力
- **主动日常分享（`core/persona/lifecycle.py`）**：7 项本地 0 Token 硬门禁 + 代码层 `hook_quality == "strong"` 二次复核 + 被忽略指数退避 + 低饱食度不限饭点饥饿素材；已接入 `outbound_intents` 发送前原子预占与启动 `pending -> aborted` 崩溃恢复（明确失败保留 P0-1 重试能力，发送后崩溃绝不重发）。
- **四大后台演化循环与执行器子包（`core/learning_scheduler.py` · `core/scheduler/*`）**：`LearningScheduler` 聚焦节拍编排、2 态 Readiness Gate 与休眠追赶，具体执行器拆入 `core/scheduler/{learning_tasks,video_learning,bili_browse,perception_maintenance}.py`，覆盖兴趣演化与 7 天衰减（高分兴趣并入 0 Token 唤醒词）、每日夜间反思（慢语义校准）、7 天周度人设漂移检查（只读告警）、视频学习、B 站只读浏览、本地感知维护与自我知识库维护（`prepare → validate → commit` 原子写入 + zip 快照回滚）。
- **多模态、本地轻量感知两件套（可选）与知识检索**：透明底图转码、动图首/中/尾 3 帧拼接、`thinking_level="minimal"` 静默识图与哈希缓存；可选挂载本地轻量 ONNX 两件套（通用槽位 `embedding` + `ocr`，当前使用 `bge-base-zh-v1.5-int8` 768 维 + `rapidocr-ppocrv6-small-onnx`，默认 `ENABLE_LOCAL_PERCEPTION=false` 零依赖零内存，开启后提供深层记忆/设定语义召回、四源语义近义去重、纯文字截图本地 OCR 省费截流与表情包侧车配文语义选图，无模型/异常 100% 静默回退 `v0.7.3` 规则基线）；实时 Google Search 联网搜索；`runtime/knowledge.db` 本地攻略 RAG 向量检索（支持本地/云端维度切换 staging 原子重建）。

### 4. 模型无关 Provider 组合层、独立 Token 预算、B 站 429 分类与本地常驻运维
- **模型无关 `ProviderRouter` 与 8 能力矩阵（`core/llm_providers/router.py`）**：全仓 `src/core/` 与 `src/actions/` 仅 `core/llm_providers/gemini.py` 允许导入 `google.genai`；统一 8 项稳定能力（`chat`、`background_structured`、`vision`、`web_search`、`embedding`、`thinking`、`prefix_cache`、`tools`）与 `ModelSlot` 槽位解析；支持通过 `LLM_FALLBACK_PROVIDER`（默认空值关闭）显式开启主备故障切换，按 `(provider, capability)` 维护内存熔断与单并发半开回切探针；后台结构化失败一律 fail-closed 返回 `None` 且零业务脏写，绝不退回自由文本解析。
- **独立本地 Token 预算门禁（`core/token_budget.py`）与单 claim 语义**：始终启用且与 `TokenLedger` 解耦，按本机本地日历日统计 `input_tokens + output_tokens`（不重复计入 `cached_tokens`），支持 4 项热重载键（`TOKEN_BUDGET_DAILY_LIMIT=100000`、`TOKEN_BUDGET_OWNER_RESERVE=20000`、`TOKEN_BUDGET_INPUT_RESERVE=2048`、`TOKEN_BUDGET_MAX_CALL_RESERVATION=8192`）；一次逻辑请求仅预占单个 claim（主败备成记双尝试 `TokenLedger` 但仅按最终成功用量结算一次预算、主备全败释放同一 claim）；超限时按 `background → group → owner_dm` 顺序确定性降级，缺失仓储或 `daily_limit < owner_reserve` 统一 fail-closed 拒发。
- **可观测性与脱敏遥测**：三分流日志（`bot.log` / `error.log` / `http.log`）、`LLMErrorReporter` 按 `(provider, capability, operation, category)` 去重冷却脱敏告警（主败备成自动抑制告警，仅全败发送合并脱敏告警）、默认关闭的 `TokenLedger`（逐条记录真实 `provider` 与解析模型名）与 `TelemetryWriter` 交互遥测（已彻底清理废弃 D2 热评被动采集，同时保留视频阅读所需的 `BilibiliClient.get_hot_comments()`）。
- **B 站视频阅读与评论区外设**：两段式视频理解（先客观汇总写入 `media_cache`，再交 `BotBrain` 主观评价，支持可选 Tier 2 `ffmpeg` 关键帧拼图与跨重启连续的低频只读自主刷 B 站）；评论区外设采用 `bilibili:thread:{opaque_key}` 隔离、唯一核心 `reduce_risk_state` + `scope_runtime_state` 风控（412 熔断跨重启拦截）、统一 HTTP/API/凭证 429 限流分类与按类别冷却脱敏告警（不误报 Cookie 失效、不改写凭证、不误触发 412 熔断）、0 Token 引战下限、实弹强制人工审批队列与缺失仓库 fail-closed。
- **只读全仓自检、Local Alpha 常驻运维与独立 `Desktop/` 桥接（`tools/doctor.py`、`tools/muai_*` & `src/adapters/desktop/`）**：`tools/doctor.py` 提供默认 100% 离线只读零写入自检（SQLite URI `mode=ro`、JSON schema v1、严格脱敏、`--live` 显式网络只读）；独立进程 `muai_supervisor.py` 提供防双开、10 秒优雅退出、崩溃退避与 `FAILED` 人工恢复门禁，配合无黑框启动器 `muai_launcher.py`、Windows 计划任务托管与统一 IPC/CLI/MCP 薄客户端；原旧 Web 面板已于 `v0.8.0` 正式退役，由仓库根目录独立 `Desktop/` Tauri v2 纯 2 窗陪伴桌宠与 6-Tab 星轨主人控制中心替代（Python 侧通过 `src/adapters/desktop/` 极薄 `127.0.0.1` Bearer 头鉴权桥接，默认 `ENABLE_DESKTOP_BRIDGE=false`；`Desktop/` 严禁直连业务 SQLite 或 `.env`，关闭桌宠不影响后台核心）。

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
├── tools/                      # 常驻运维（muai_supervisor / muai_launcher / muai_ctl / muai_mcp_bridge / muai_alpha_drill）、doctor 自检与开发工具
├── tests/                      # 模块化离线测试套件（931 项，100% 离线，支持 unittest / pytest；全仓 mypy src 195 源文件 0 错误）
└── src/                        # 四层单向解耦源码
    ├── main.py                 # 入口：三分流日志 + 单实例锁 + --control-stdio + 组合根装配启动
    ├── core/                   # 【大脑】四段认知插槽与窄依赖核心（零 adapters/integrations 导入）
    │   ├── brain.py / wiring.py / desktop_service.py / config.py / config_schema.py / protocol.py / runtime_context.py / lifecycle_wake.py / path_policy.py
    │   ├── pipeline/           # 四段回复管线模块化子包（orchestrator / deps / scratch / turn_trace / perceive / plan / execute / delivery / cognition/*）
    │   ├── reply_pipeline.py   # 重导出兼容壳（AST 守卫禁止 src/ 新代码导入）
    │   ├── cognition/          # 感知与表达纯函数 DTO（perception / expression / stages）+ context_dedup / auto_web_search / execution_guard / network_guard / eval_metrics
    │   ├── assets/             # 本地内容资产子包（lore / stickers / sticker_ocr / catchphrases / memes / foods）
    │   ├── content_assets.py   # 重导出兼容壳（AST 守卫禁止 src/ 新代码导入）
    │   ├── scheduler/          # 后台任务执行器子包（learning_tasks / video_learning / bili_browse / perception_maintenance，零 core.brain 耦合）
    │   ├── learning_scheduler.py # 后台节拍编排、2 态 Readiness Gate、休眠追赶与既有对外门面
    │   ├── llm.py / llm_tasks/ / llm_providers/ / token_budget.py # ModelGateway（保留 GeminiLLM 过渡别名）+ 领域任务子包 + 8 能力 ProviderRouter + 独立预算
    │   ├── memory/             # SQLite v10：living_memory/* 子仓库 + living_memory_store.py（重导出兼容壳，src/ 禁导）+ approval_service.py + memory_production / migrations / privacy_membrane
    │   └── persona/ / simulation/ / perception/ / commands/ / knowledge/ / doctor.py
    ├── integrations/           # 【协议层】common 凭证、只读执行器与 url_safety 短链防 SSRF / onebot_v11 / napcat / bilibili（零 core/adapters 依赖）
    ├── adapters/               # 【外设层】common 通用护栏 / qq / bilibili / desktop（bridge_server / ws_hub / http_codec / dto / adapter / factory；11 端点；零 core.brain 导入）
    ├── skills/                 # 【技能层】star_citizen_guide / video_watcher
    └── actions/                # 【动作层】feed_bot / keyword_sticker / memory_recall / repeat_plus_one / bili_search（零厂商 SDK 导入）
```

---

## 快速开始

### 1. 环境准备
- Python **3.13+**（依赖 `google-genai>=3.0.0`）
- 已启用 **OneBot v11 正向 WebSocket Server**（默认 `ws://127.0.0.1:3001`）的 NapCatQQ
- 有效的 `GEMINI_API_KEY`（或切换 `LLM_PROVIDER=openai_compat` 并填写兼容端点）

```bash
# 基础轻量安装（默认不含 ONNX，零额外体积，100% 可运行）
pip install -r requirements.txt

# 可选：启用本地轻量感知两件套（onnxruntime + tokenizers 1.x + rapidocr 3.x）时额外安装
pip install -e ".[local-perception]"
```

> **本地轻量感知可选插件说明（默认 `ENABLE_LOCAL_PERCEPTION=false` 关闭）**：
> - 未安装可选依赖或保持默认关闭时，零 ONNX 导入、零额外内存，100% 走 `v0.7.3` 纯规则基线；
> - 通用模型槽位与当前使用权重：
>   - `ChatRobot/runtime/models/embedding/`（槽位 ID：`embedding`）：当前使用 **`bge-base-zh-v1.5-int8`**（768 维，`BAAI/bge-base-zh-v1.5` INT8 ONNX，MIT；亦可按需替换为 `bge-small-zh-v1.5-int8` 512 维等轻量化权重）；
>   - `ChatRobot/runtime/models/ocr/`（槽位 ID：`ocr`）：当前使用 **`rapidocr-ppocrv6-small-onnx`**（`PP-OCRv6 small` ONNX，Apache-2.0，可直接取自 `rapidocr>=3.0.0` 内置权重）；
> - 如需启用，安装 `.[local-perception]` 后将经 SHA-256 清单封装的权重放置于上述目录（含 `meta.json`，系统绝不自动联网下载），先运行 `python tools/dev_cli.py verify-models` 离线核验通过，再在 `.env` 配置以下 15 项可选键（详见 `.env.example`）：
>   - 总开关与模型目录：`ENABLE_LOCAL_PERCEPTION`（默认 `false`）、`LOCAL_MODELS_DIR`（默认 `runtime/models`）
>   - 受控 ONNX 执行器（6 项）：`LOCAL_ONNX_THREADS`（`1..2`，默认 `2`）、`LOCAL_ONNX_MAX_IN_FLIGHT`（默认 `4`）、`LOCAL_ONNX_TIMEOUT_SECONDS`（默认 `3.0`）、`LOCAL_ONNX_IDLE_UNLOAD_SECONDS`（默认 `600`）、`LOCAL_ONNX_FAILURE_THRESHOLD`（默认 `3`）、`LOCAL_ONNX_COOLDOWN_SECONDS`（默认 `300`）
>   - Embedding 插件 ①（3 项）：`ENABLE_LOCAL_EMBEDDING`（默认 `true`）、`LOCAL_EMBEDDING_DEDUP_THRESHOLD`（默认 `0.86`）、`LOCAL_EMBEDDING_LORE_MIN_SCORE`（默认 `0.72`）
>   - OCR 插件 ②（4 项）：`ENABLE_LOCAL_OCR`（默认 `true`）、`LOCAL_OCR_MIN_CONFIDENCE`（默认 `0.78`）、`LOCAL_OCR_MIN_CHARS`（默认 `12`）、`LOCAL_OCR_SKIP_CLOUD_VISION`（默认 `true`）

### 2. 配置 `.env` 与封存实例
复制 `.env.example` 为 `.env` 并填写核心配置（除第 1 节连接、代理与桌面桥接监听配置外，其余参数保存即热重载；桌面桥接 5 项键：`ENABLE_DESKTOP_BRIDGE=false`、`DESKTOP_BRIDGE_HOST=127.0.0.1`、`DESKTOP_BRIDGE_PORT=0` 三项重启生效且非回环 fail-fast，`DESKTOP_TOUCH_COOLDOWN_SECONDS=20`、`DESKTOP_STATE_PUSH_MIN_INTERVAL_SECONDS=1.0` 两项热重载；单轮决策追踪 2 项热重载键：`ENABLE_TURN_TRACE=false`、`TURN_TRACE_MAX_ITEMS=50`（`10–200`），详见 `.env.example`）：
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

### 3. 启动、运维与独立 `Desktop/` 桌宠陪伴端
- **无黑框后台常驻（推荐）**：使用仓库根目录 `start_alpha.bat` / `stop_alpha.bat` 一键按序拉起或安全停机（NapCat + Supervisor/MUAI + 已构建的 `Desktop/` 桌宠），或通过 CLI 管理：
  ```bash
  python tools/muai_ctl.py status
  python tools/muai_ctl.py restart
  ```
- **独立 `Desktop/` 陪伴桌宠与主人控制中心（Windows 10/11，可选）**：
  1. 在 `ChatRobot/.env` 中开启 `ENABLE_DESKTOP_BRIDGE=true`（默认 `false`）并重启核心；
  2. （可选）在仓库根目录离线导入外置 MIT 动作素材包（原片不入 Git；装有 `ffmpeg` 时自动并行烘焙身高归一化透明 WebP 雪碧图，未装时自动回退 `.webm` 直通，未导入时使用内置 `fallback_static`）：
     ```bash
     python Desktop/scripts/import_asset_pack.py --source <pack_dir> --pack-id catgirl_default --mode auto --tier full
     ```
  3. 在仓库根目录安装前端依赖、执行离线自检并构建或热重载调试桌宠（右键桌宠开启 6-Tab 星轨控制中心，关闭桌宠**不会**停止后台 MUAI 核心与 Supervisor）：
     ```bash
     npm.cmd --prefix Desktop install
     npm.cmd --prefix Desktop run check
     cargo build --manifest-path Desktop/src-tauri/Cargo.toml --release     # 正式构建内嵌前端的 muai-desktop.exe
     # 前端热重载调试：先启动 npm.cmd --prefix Desktop run dev，再运行 cargo run --manifest-path Desktop/src-tauri/Cargo.toml --no-default-features
     ```
- **经典终端启动**：双击 `start.bat` 或执行 `python src/main.py`，按 `Ctrl+C` 安全停机。
- **B 站小号登录（可选）**：运行 `python tools/bili_login.py` 扫码写入 `runtime/bili_credentials.json`。

---

## 常用指令一览

> 群聊默认需带前缀 **`暮暮`**（如 `暮暮 /帮助`，可在 `.env` 修改 `COMMAND_PREFIX`），或 `@机器人` 后发 `/指令`；私聊可直接发 `/指令`。公开渠道自动跳过所有指令。

### 普通指令
| 指令 | 说明 |
| :--- | :--- |
| `暮暮 /帮助` | 查看普通指令菜单（管理员发 `暮暮 /帮助 管理` 查看运维指令，兼容 `/help`） |
| `暮暮 /投喂 <食物>` | 0 Token 更新全局饱食度并获得人设短反馈（兼容 `/feed`） |
| `暮暮 /看视频 <BV/链接>` | 读取并客观总结 B 站视频（优先命中 `media_cache` 缓存） |
| `暮暮 /搜B站 <关键词>` | 只读搜索 B 站视频并返回前 5 条链接 |
| `暮暮 /更新日志 [条数]` | 查看近期版本更新内容 |
| `暮暮 /总结 [数量/时间]` | 总结聊天记录（如 `/总结 100`、`/总结 今天`、`/总结 6h`，兼容 `/summary`） |
| `暮暮 /查攻略 <问题>` | 检索 `knowledge/` 中的攻略向量库并回答 |
| `暮暮 /搜索 <问题>` | 实时联网搜索并用人设口吻回答 |
| `暮暮 /梗` | 查看本会话与全局热梗词典 |

### 管理员指令（`OWNER_QQ` 与 `ADMIN_USERS`）
| 指令 | 说明 |
| :--- | :--- |
| `暮暮 /状态 [详细]` | 查看精简状态或完整运行诊断（含双尺度情绪/精力/饱食度/监听窗口/报错监控，群聊自动脱敏，兼容 `/status`） |
| `暮暮 /猫薄荷` | 回满精力与社交电量并解除低电量休整 |
| `暮暮 /静音` / `/恢复` / `/清空上下文` | 静音会话、恢复回复或清空短期聊天流水 |
| `暮暮 /档案 [看\|记\|忘\|关系\|忘关系\|提炼]` | 查看或管理本会话成员备注、群友关系与性格档案（支持顶层快捷 `暮暮 /记住 [@群友] <内容>`） |
| `暮暮 /梗 [学 <词> <含义> [触发] \| 忘 <词>]` | 管理本会话热梗词典 |
| `暮暮 /白名单 [看\|加群\|删群\|加私聊\|删私聊\|加友军\|删友军 <ID>]` | 查看或热修改 QQ 白名单与友军并原子写回 `.env` |
| `暮暮 /b站 [状态\|待审\|通过 <ID>\|拒绝 <ID>\|只读\|恢复\|演练 <开\|关>\|刷]` | 查看 B 站风控状态、审批待发评论队列（幂等 + TTL + 熔断复核）、切换演练模式、手动熔断/恢复或触发自主只读浏览 |
| `暮暮 /更新知识库` | 增量更新攻略向量索引 |

### 主人深层记忆、文本看板与审批指令（仅 `OWNER_QQ`）
| 指令 | 说明 |
| :--- | :--- |
| `/看板`（或 `/状态 看板`） | **仅限主人私聊**：零 SQLite 写入渲染 5 段运行与情绪文本看板（情绪基调 / 活跃 8 维情绪味道 / 待跟进小纸条 / 记忆待审队列 / 风控与治理开关）；非主人、群聊（含群内主人）与公域前置 0 私密 SQL 拦截 |
| `暮暮 /主人记忆 [看\|记 [私密] <内容>\|忘 <ID或词>\|同步]` | 查看（群内自动隐藏 `[仅私聊]`）、写入（加 `私密` 严格仅限私聊）、删除或立即提炼主人全局深层记忆 |
| `/记忆 [待审\|通过 <ID>\|拒绝 <ID>]` | **仅限主人私聊**：查看、晋升或拒绝待审活体记忆候选（拒绝原子落墓碑防复活；兼容快捷别名 `/记忆待审`、`/记忆通过 <ID>`、`/记忆拒绝 <ID>`；非主人/群聊/公域零 SQL 拦截） |

---

## 本地测试、验收与调试

在 `ChatRobot/` 目录下运行（全部 100% 离线，不访问真实网络/LLM/生产库）：

```bash
# 1. 统一离线验收门禁（自动隔离回环代理 + 增量 ruff + ruff format + mypy + 全量 931 项单测；快速静态检查可加 --lint-only）
python tools/verify_offline.py
# 版本封板或推送前对齐远端 CI 检查范围：
python tools/verify_offline.py --base origin/main
# （在仓库根目录）独立 Desktop/ 前端与 Rust 离线自检：
# npm.cmd --prefix Desktop run check
# cargo check --manifest-path Desktop/src-tauri/Cargo.toml --offline
# cargo test --manifest-path Desktop/src-tauri/Cargo.toml --offline

# 2. 全量或定向单元测试
python -m unittest discover -s tests -v
python tools/dev_cli.py unit test_memory.py

# 3. 只读全仓自检与本地感知模型清单校验（默认离线零写入、脱敏输出；退出码 0/1/2）
python tools/doctor.py
python tools/doctor.py --json
# 离线只读核验 runtime/models/<plugin_id>/meta.json 与权重 SHA-256（可选 --models-dir / --json）
python tools/dev_cli.py verify-models
python tools/dev_cli.py verify-models --json
# 显式开启只读网络探测（可选附加 --bvid BV... 检查视频详情/字幕/热评）
python tools/doctor.py --live
# 显式发送一条 QQ 探针（必须同时提供以下 4 个参数，否则固定 SKIPPED）
python tools/doctor.py --live --probe-send --qq-target <target> --confirm-send

# 4. 自助排错、仿真与离线回放
python tools/dev_cli.py inspect-prompt       # 透视拼装后的 Prompt 结构
python tools/simulate_state.py --dry-run     # 离线状态机昼夜仿真
python tools/eval_replay.py --dry-run        # 离线评测回放与体积统计
python tools/muai_alpha_drill.py             # Local Alpha 常驻运维全链路演练
python tools/dev_cli.py chat                 # 终端模拟聊天（需 API Key）
```

---

## 常见问题

- **提示「检测到已有另一个实例正在运行」**：内置 `runtime/bot.lock` 防双开锁生效；先关闭旧窗口（或执行 `stop_alpha.bat`）再启动。
- **如何排查运行问题**：先在 `ChatRobot/` 下运行 `python tools/doctor.py`（默认离线只读、不触碰数据库与日志，排查配置、路径、schema v10、磁盘、风控及依赖）；常规业务看 `logs/bot.log`（7 天），异常堆栈看 `logs/error.log`（14 天），底层 HTTP/SDK 请求看 `logs/http.log`（3 天）；模型报错会自动脱敏私聊 `OWNER_QQ` 并归档至 `logs/llm_errors.log`。
- **每日预算调优**：可在 `.env` 中热调整 `TOKEN_BUDGET_DAILY_LIMIT`（默认 `100000`）与 `TOKEN_BUDGET_OWNER_RESERVE`（默认 `20000`）；注意必须保持 `TOKEN_BUDGET_DAILY_LIMIT >= TOKEN_BUDGET_OWNER_RESERVE`，否则出于防误配安全策略（fail-closed）将拒绝所有模型调用。
- **如何新增自然语言互动表情包**：直接编辑 `prompts/lexicon/keyword_stickers.txt` 新增一行 `动作名 | 表情编号 | 触发场景说明`，保存即热生效。
