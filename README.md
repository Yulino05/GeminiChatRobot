# MUAI（Multi-platform Unified Agent Interface）

> **多平台统一智能体接口** — 基于 Google Gemini API 的单一生命体跨平台陪伴机器人（示例人设：暮暮）

[![Version](https://img.shields.io/badge/dynamic/regex?url=https%3A%2F%2Fraw.githubusercontent.com%2FYulino05%2FGeminiChatRobot%2Fmain%2Fdocs%2FUPDATELOG.md&search=%23%23%20(v%5B0-9%5D%2B%5C.%5B0-9%5D%2B%5C.%5B0-9%5D%2B)&replace=%241&label=version&color=blue)](./docs/UPDATELOG.md)
[![Python](https://img.shields.io/badge/python-3.13%2B-3776AB)](./ChatRobot/pyproject.toml)

本仓库采用**协议端与机器人本体分离 + 「大脑 (`core/`) / 外设 (`adapters/`) / 协议集成 (`integrations/`) / 技能 (`skills/`) / 互动工具 (`actions/`)」解耦**结构，采用 **MUAI 生命实例架构**（蓝图人设与运行期实例分离、全局单一情绪/精力/饱食度状态机、分活跃度随机窗口监听、可培养兴趣、夜间反思、主动陪伴与跨平台视频阅读）。

## 目录结构

```text
GeminiChatRobot/
├── docs/
│   ├── UPDATELOG.md       # 版本更新日志（全项目动态版本号唯一真相源，机器人热读取）
│   ├── ROADMAP.md         # 未来版本主路线图（v0.7.0 → v1.0.0 唯一真相源）
│   ├── DATABASE_SCHEMA.md # SQLite 数据库表结构与首次建库说明（启动自动建表，无需手动执行 SQL）
│   ├── PERSONA_AND_PROMPTS_GUIDE.md # 人设蓝图、提示词模板与表情包分桶开源自定义指南
│   ├── AGENTS_PLAN_STANDARD.md # 版本计划书撰写与文档命名标准
│   ├── future/            # 独立支线计划（<topic>_plan.md）
│   └── archive/           # 已完成版本施工书、历史人设与 superseded/ 被替代草案
├── start_all.bat          # 经典一键启动（终端黑框模式：NapCat + 机器人）
├── start_alpha.bat        # Local Alpha 一键无黑框后台启动（静默 NapCat + Supervisor + 星光控制面板）
├── stop_alpha.bat         # Local Alpha 一键按序安全关闭（控制面板 -> MUAI+Supervisor -> NapCat）
├── NapCat/                # 协议端目录（NapCatQQ + 内置 QQ 运行环境）
│   └── start_napcat.bat   # 单独启动 NapCat
└── ChatRobot/             # 机器人本体（完全自包含，可独立打包迁移）
    ├── README.md          # 机器人完整功能、配置与指令文档
    ├── start.bat          # 单独启动机器人本体
    ├── personas/          # 纯声明式人设蓝图（personas/<name>/persona.md）
    └── instances/         # 运行期生命实例（含只读 id_snapshot.md 与独立 memory.db）
```

## 快速启动

1. **首次使用（配置 `.env` + 封存实例）**：
   - 在 `ChatRobot/` 中复制 `.env.example` 为 `.env`（填写 `GEMINI_API_KEY`、白名单群号、管理员 QQ 等）；
   - 首次克隆仓库（或后续修订 `personas/mumu/persona.md`）后，执行内置无损封存脚本即可生成/刷新只读 `instances/mumu_main/id_snapshot.md`（绝不触碰 `memory.db`，首次启动会自动建库，详见 [docs/DATABASE_SCHEMA.md](./docs/DATABASE_SCHEMA.md)）：
     ```bash
     cd ChatRobot
     python tools/reseal_persona.py
     ```
2. **一键启动**：
   - **无黑框后台常驻（推荐）**：双击根目录 `start_alpha.bat`，自动静默启动 NapCat、无黑框常驻 Supervisor + MUAI，并打开「星光陪伴」本机控制面板（`http://127.0.0.1:8765`，关闭网页不影响后台运行）；如需彻底关机下线，双击 `stop_alpha.bat` 按序安全关闭全部服务。
   - **经典终端模式**：双击根目录 `start_all.bat`：
     - 若 NapCat（默认 WebUI 端口 `6099`）未运行，会自动在新窗口启动 `NapCat/start_napcat.bat` 并等待初始化；
     - 随后自动启动 `ChatRobot/start.bat`。
3. **单独重启机器人**：NapCat 保持运行无需重启，只需在机器人窗口按 `Ctrl+C` 安全退出后，再次双击 `ChatRobot/start.bat`。
4. **版本管理**：版本号自动与 [docs/UPDATELOG.md](./docs/UPDATELOG.md) 同步；如需切换多套机器人本体目录，只需修改 `start_all.bat` 顶部的 `ROBOT_DIR` 路径即可。

## B 站账号登录（可选，用于评论区 `@` 互动与视频阅读）

> 请务必使用 **B 站独立小号**，凭证文件 `ChatRobot/runtime/bili_credentials.json` 已加入 `.gitignore`，切勿提交至公开仓库。

### 方式 A：命令行二维码扫码登录（推荐）
在 `ChatRobot/` 目录下运行内置扫码脚本，用手机 B 站小号扫码确认后会自动原子写入凭证文件（并附带 `refresh_token` 便于续期检测）：
```bash
cd ChatRobot
python tools/bili_login.py
```

### 方式 B：手动提取浏览器 Cookie 写入凭证文件（备用）
1. 在浏览器无痕窗口登录 B 站独立小号，打开 `https://www.bilibili.com`；
2. 按 `F12` 打开开发者工具 → **Application / 存储** → **Cookies** → `https://www.bilibili.com`，复制 `SESSDATA`、`bili_jct`、`DedeUserID`（以及可选的 `buvid3`）；
3. 手动创建或编辑 `ChatRobot/runtime/bili_credentials.json`，填入以下 JSON 结构后保存：
```json
{
  "SESSDATA": "你的_SESSDATA",
  "bili_jct": "你的_bili_jct",
  "DedeUserID": "你的_UID",
  "buvid3": "可选_buvid3"
}
```
4. 登录完成后，在 `ChatRobot/.env` 中按需开启 `ENABLE_BILIBILI_ADAPTER=true`（建议先保持 `BILI_DRY_RUN=true` 演练验证，确认无误后再通过 QQ 发送 `暮暮 /B站演练模式 关` 切入实弹）。

详细的功能说明、MUAI 架构、热修配置、群聊指令与本地测试方式，请参阅 **[ChatRobot/README.md](./ChatRobot/README.md)**。
