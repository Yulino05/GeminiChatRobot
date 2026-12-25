# GeminiChatRobot（v0.5.0 · 多平台 Gemini 聊天陪伴机器人 · 及其猫）

本仓库采用**协议端与机器人本体分离 + 「大脑 (`core/`) / 外设 (`adapters/`) / 协议集成 (`integrations/`) / 技能 (`skills/`) / 互动工具 (`actions/`)」解耦**结构，采用 **MUAI 生命实例架构**（蓝图人设与运行期实例分离、全局单一情绪/精力/饱食度状态机、可培养兴趣、夜间反思、主动陪伴与跨平台视频阅读）。

## 目录结构

```text
GeminiChatRobot/
├── docs/
│   ├── CHANGELOG.md       # 版本更新日志（全项目动态版本号唯一真相源，机器人热读取）
│   └── archive/           # 历史规划与旧版人设归档
├── start_all.bat          # 一键联合启动（自动检测/启动 NapCat + 机器人）
├── NapCat/                # 协议端目录（NapCatQQ + 内置 QQ 运行环境）
│   └── start_napcat.bat   # 单独启动 NapCat
└── ChatRobot/             # 机器人本体（完全自包含，可独立打包迁移）
    ├── README.md          # 机器人完整功能、配置与指令文档
    ├── start.bat          # 单独启动机器人本体
    ├── personas/          # 纯声明式人设蓝图（personas/<name>/persona.md）
    └── instances/         # 运行期生命实例（含只读 id_snapshot.md 与独立 memory.db）
```

## 快速启动

1. **首次使用**：先在 `ChatRobot/` 中参考 `.env.example` 配置 `.env`（填写 `GEMINI_API_KEY`、白名单群号、管理员 QQ 等）。
2. **一键启动**：双击根目录 `start_all.bat`：
   - 若 NapCat（默认 WebUI 端口 `6099`）未运行，会自动在新窗口启动 `NapCat/start_napcat.bat` 并等待初始化；
   - 随后自动启动 `ChatRobot/start.bat`。
3. **单独重启机器人**：NapCat 保持运行无需重启，只需在机器人窗口按 `Ctrl+C` 安全退出后，再次双击 `ChatRobot/start.bat`。
4. **版本管理**：版本号自动与 [docs/CHANGELOG.md](./docs/CHANGELOG.md) 同步；如需切换多套机器人本体目录，只需修改 `start_all.bat` 顶部的 `ROBOT_DIR` 路径即可。

详细的功能说明、MUAI 架构、热修配置、群聊指令与本地测试方式，请参阅 **[ChatRobot/README.md](./ChatRobot/README.md)**。
