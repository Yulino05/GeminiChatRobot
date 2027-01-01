# MUAI（Multi-platform Unified Agent Interface）

> **多平台统一智能体接口** — 基于内核四段认知管线与供应商无关 `ProviderRouter`（Gemini 原生 / OpenAI-compatible 显式主备切换）的单一生命体跨平台陪伴机器人（示例人设：暮暮）

[![Version](https://img.shields.io/badge/dynamic/regex?url=https%3A%2F%2Fraw.githubusercontent.com%2FYulino05%2FGeminiChatRobot%2Fmain%2Fdocs%2FUPDATELOG.md&search=%23%23%20(v%5B0-9%5D%2B%5C.%5B0-9%5D%2B%5C.%5B0-9%5D%2B(%3F%3A%5C.%5B0-9%5D%2B)%3F)&replace=%241&label=version&color=blue)](./docs/UPDATELOG.md)
[![Python](https://img.shields.io/badge/python-3.13%2B-3776AB)](./ChatRobot/pyproject.toml)

本仓库采用**协议端与机器人本体物理分离 + 四层单向解耦（`core/` · `integrations/` · `adapters/` · `skills/` & `actions/`）+ `core/cognition/` 四段单向认知插槽**架构，以 **MUAI 生命实例（schema v10）** 为核心：蓝图人设与只读实例封存分离、快慢双尺度情绪与施密特迟滞作息、仅限主人私聊的 8 维正负双极拟真人类情绪味道层（3 条表驱动阶段链 + 单链互斥 + 习惯化/告别闭合/停机休眠离线空白防误触）、单向隐私膜（`PrivacyMembrane`）叠加双道公域表达硬门禁（Gate 1 / Gate 2）保障公域零泄露、`ExecutionGuard` 8 步 AI 工具能力与 `outbound_intents` 副作用门禁、双层单向合规 SSRF/防 DNS Rebinding IP 钉死防护（`core/network_guard.py` + `integrations/common/url_safety.py`）、挂载 `ExpressionPlan` 的场景自适应 `thinking_level`、0-Token 规则触发自动联网搜索与 4 项离线回归指标、主人私聊 5 段文本 `/看板`、可选轻量本地 ONNX 感知两件套（通用槽位 `embedding` + `ocr`，当前使用 `bge-base-zh-v1.5-int8` 768 维 + `rapidocr-ppocrv6-small-onnx`，独立可选依赖组 `.[local-perception]`，默认关闭零依赖）、适配器窄接口（`core/protocol.py` `AdapterHostPort`）与组合根装配（`core/wiring.py`）、8 能力模型无关 `ProviderRouter`（显式 `LLM_FALLBACK_PROVIDER` 故障切换 + 单 claim 独立本地 Token 预算门禁 + 双尝试账本）、跨重启调度连续性、0 Token 群聊动态监听窗口、B 站核心风控与统一 429 限流分类、默认只读离线的 `tools/doctor.py` 全仓自检（18 项检查），以及独立进程托管的 Local Alpha 本地常驻与本机控制面板。

## 仓库目录结构

```text
GeminiChatRobot/
├── AGENTS.md                        # Agent 开发导航与 5 条不可逾越硬红线
├── docs/
│   ├── guides/                      # 面向初次部署与自定义用户的指南（首次部署、人设与提示词）
│   │   ├── FIRST_TIME_DEPLOY.md     # 新手零踩坑初次部署指南
│   │   └── PERSONA_AND_PROMPTS_GUIDE.md # 人设蓝图、提示词模板与表情包分桶自定义指南
│   ├── ARCHITECTURE_AND_FEATURES.md # 当前模块、主线程关系与功能全景（唯一现状视图）
│   ├── ROADMAP.md                   # 未来版本排期与 schema 归属（唯一真相源）
│   ├── UPDATELOG.md                 # 版本更新日志（动态版本号来源，机器人热读取）
│   ├── DATABASE_SCHEMA.md           # SQLite schema v10 表结构与自动增量迁移说明
│   ├── AGENTS_PLAN_STANDARD.md      # 版本计划书撰写、命名与编审标准
│   ├── updatePlans/                 # 待施工主线计划书与独立支线设计
│   ├── archive/                     # 已完成版本归档施工书（v0.4.0 → v0.7.4.1，一版本一文件）
│   └── release/                     # 各版本发布留证总报告（一级平铺，如 v0.7.0_release_report.md 至 v0.7.4.1_release_report.md）
├── start_alpha.bat                  # Local Alpha 一键无黑框常驻（静默 NapCat + Supervisor + 星光控制面板）
├── stop_alpha.bat                   # Local Alpha 一键按序安全关闭（面板 -> MUAI+Supervisor -> NapCat）
├── start_all.bat                    # 经典终端模式一键启动（NapCat + 机器人黑框）
├── NapCat/                          # 协议端目录（NapCatQQ + 内置 QQ 运行环境）
│   └── start_napcat.bat             # 单独启动 NapCat
└── ChatRobot/                       # 机器人本体（完全自包含，可独立打包迁移）
    ├── README.md                    # 本体完整功能、配置、指令与运维调试手册
    ├── start.bat                    # 单独启动机器人本体
    ├── personas/                    # 纯声明式人设蓝图（personas/<name>/persona.md）
    └── instances/                   # 运行期生命实例（含只读 id_snapshot.md 与独立 memory.db）
```

## 快速启动

> 首次部署完整图文步骤与常见问题速查，请参阅 **[docs/guides/FIRST_TIME_DEPLOY.md](./docs/guides/FIRST_TIME_DEPLOY.md)**。

1. **首次使用（配置 `.env` + 封存实例 + 只读自检）**
   - 在 `ChatRobot/` 中复制 `.env.example` 为 `.env`（填写 `GEMINI_API_KEY`、白名单群号、`OWNER_QQ` 等；独立本地 Token 预算 4 项配置 `TOKEN_BUDGET_*` 与 v0.7.5 新增的 11 项情绪/自适应思考/自动联网搜索/SSRF 与工具治理热重载键均在 `.env.example` 提供保守默认值）；
   - 首次克隆仓库或修改 `personas/mumu/persona.md` 后，运行内置无损封存脚本生成/刷新只读 `instances/mumu_main/id_snapshot.md`（绝不触碰 `memory.db`，首次启动会自动完成 schema v10 建库或从 v9 备份后自动迁移，详见 [docs/DATABASE_SCHEMA.md](./docs/DATABASE_SCHEMA.md)）：
     ```bash
     cd ChatRobot
     python tools/reseal_persona.py
     python tools/doctor.py          # 默认离线只读自检（零写入、脱敏输出，支持 --json / --live）
     ```
   - **可选本地轻量感知插件（默认 `ENABLE_LOCAL_PERCEPTION=false` 关闭）**：基础安装无需 ONNX；如需启用本地通用槽位 `embedding`（当前使用 `bge-base-zh-v1.5-int8` 768 维）与 `ocr`（当前使用 `rapidocr-ppocrv6-small-onnx`）（共 15 项可选配置键），可在 `ChatRobot/` 下执行 `pip install -e ".[local-perception]"`（`onnxruntime` + `tokenizers>=1.0.0` + `rapidocr>=3.0.0`），放置经 `meta.json` SHA-256 封装的本地权重至 `runtime/models/embedding/` 与 `runtime/models/ocr/` 并运行 `python tools/dev_cli.py verify-models` 离线核验（详见 [ChatRobot/README.md](./ChatRobot/README.md)）。
2. **一键启动**
   - **无黑框后台常驻（推荐）**：双击根目录 `start_alpha.bat`，自动静默启动 NapCat、无黑框常驻 Supervisor + MUAI，并打开「星光陪伴」本机控制面板（`http://127.0.0.1:8765`，关闭网页不影响后台运行）；如需彻底停机，双击 `stop_alpha.bat` 按序安全关闭全部服务。
   - **经典终端模式**：双击根目录 `start_all.bat`，自动检测并启动 NapCat（默认 WebUI 端口 `6099`）与 `ChatRobot/start.bat`。
3. **单独重启机器人**：NapCat 无需重启，终端模式下按 `Ctrl+C` 安全退出后重开 `ChatRobot/start.bat`；常驻模式下可直接在控制面板或 `python tools/muai_ctl.py restart` 重启。
4. **版本管理**：版本号自动与 [docs/UPDATELOG.md](./docs/UPDATELOG.md) 同步；切换多套机器人目录时只需修改 `start_all.bat` 顶部 `ROBOT_DIR`。

## B 站账号登录（可选，用于视频阅读与评论区外设）

> 请务必使用 **B 站独立小号**，凭证文件 `ChatRobot/runtime/bili_credentials.json` 已加入 `.gitignore`，切勿提交至公开仓库。

### 方式 A：命令行二维码扫码登录（推荐）
在 `ChatRobot/` 目录下运行扫码脚本，手机 B 站小号扫码确认后自动原子写入凭证（含 `refresh_token` 便于续期检测）：
```bash
cd ChatRobot
python tools/bili_login.py
```

### 方式 B：手动提取浏览器 Cookie（备用）
1. 在浏览器无痕窗口登录 B 站独立小号，打开 `https://www.bilibili.com`；
2. 按 `F12` → **Application / 存储** → **Cookies** → `https://www.bilibili.com`，复制 `SESSDATA`、`bili_jct`、`DedeUserID`（及可选 `buvid3`）；
3. 手动创建 `ChatRobot/runtime/bili_credentials.json` 并填入：
```json
{
  "SESSDATA": "你的_SESSDATA",
  "bili_jct": "你的_bili_jct",
  "DedeUserID": "你的_UID",
  "buvid3": "可选_buvid3"
}
```
4. 默认 `ENABLE_BILIBILI_ADAPTER=false`、`BILI_DRY_RUN=true`。开启评论区外设后建议先演练验证；即使切换为 `BILI_DRY_RUN=false` 实弹模式，所有发评仍强制进入**人工审批队列**（QQ 侧 `/B站待审`、`/B站通过 <ID>`）并受核心风控与 `outbound_intents` 崩溃防重发保护。

---

详细功能、热修配置、指令列表、Local Alpha 运维与离线测试指南，请参阅 **[ChatRobot/README.md](./ChatRobot/README.md)**；完整模块与主线程架构请参阅 **[docs/ARCHITECTURE_AND_FEATURES.md](./docs/ARCHITECTURE_AND_FEATURES.md)**。
