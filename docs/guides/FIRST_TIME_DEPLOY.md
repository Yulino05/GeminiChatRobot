# MUAI 初次部署指南（First-Time Deployment）

> 面向首次克隆本仓库的用户，按以下 6 步即可从零完成配置、封存实例并稳定启动（当前基线：**v0.8.0 · schema v10**）。

---

## 1. 环境准备

- **Python 3.13+**（推荐 3.13.x）
- **NapCatQQ**：已登录机器人 QQ 小号，并启用 **OneBot v11 正向 WebSocket Server**（默认地址 `ws://127.0.0.1:3001`）
- **模型 API Key**：有效的 Google AI Studio `GEMINI_API_KEY`（或准备一个 OpenAI-compatible 兼容端点）

安装 Python 依赖：
```bash
cd ChatRobot
pip install -r requirements.txt
```

---

## 2. 最小 `.env` 配置

在 `ChatRobot/` 目录下复制 `.env.example` 为 `.env`，**首次启动只需先填下面这几项**：

```env
# 1. 连接 NapCatQQ（修改后需重启）
NAPCAT_WS_URL=ws://127.0.0.1:3001
NAPCAT_ACCESS_TOKEN=

# 如本机需要代理访问 Gemini API，取消以下两行注释并改成你的代理端口
# HTTP_PROXY=http://127.0.0.1:7890
# HTTPS_PROXY=http://127.0.0.1:7890

# 2. 模型与 API Key（默认走 Gemini 原生；如需兼容端点，把 LLM_PROVIDER 改为 openai_compat）
GEMINI_API_KEY=填写你的_API_Key
GEMINI_MODEL=gemini-helium

# 3. 白名单与主人权限（未加入白名单的群聊/私聊默认拒绝回复）
ALLOWED_GROUPS=群号1,群号2
ALLOWED_PRIVATE_USERS=你的QQ号
OWNER_QQ=你的QQ号
ADMIN_USERS=你的QQ号
```

> 除第 1 节（NapCat 连接与代理）外，其余 100+ 项运行时参数均支持保存 `.env` 后**自动热重载**，无需重启。

---

## 3. 首次封存生命实例（必须执行一次）

仓库默认不提交运行期实例目录 `ChatRobot/instances/`。首次启动前（或后续修改 `personas/mumu/persona.md` 后），在 `ChatRobot/` 目录下执行无损封存脚本：

```bash
python tools/reseal_persona.py --dry-run
python tools/reseal_persona.py
```

- 该脚本会生成只读快照 `instances/mumu_main/id_snapshot.md` 及 SHA-256 指纹；
- **不需要手动建数据库**：首次启动程序时会自动创建 `instances/mumu_main/memory.db`（schema v10），详细表结构见 [../DATABASE_SCHEMA.md](../DATABASE_SCHEMA.md)；
- **启动前只读自检（推荐）**：执行 `python tools/doctor.py`（或 `--json`）可在**零写入、纯离线、完全脱敏**前提下快速检查配置、路径权限、SQLite 状态、磁盘与可选依赖；如需联网核验 NapCat 回执或 B 站只读凭证状态，再显式附加 `--live`。

---

## 4. 启动与停止

### 方式 A：无黑框后台常驻 + `Desktop/` 陪伴桌宠与控制中心（推荐）
- **开启桌面桥接（可选）**：如希望使用独立 `Desktop/` Tauri v2 桌宠与主人控制中心，请在 `ChatRobot/.env` 中设置（默认 `false` 保持无桌面部署兼容，保存后需重启核心生效）：
  ```env
  ENABLE_DESKTOP_BRIDGE=true
  ```
- **启动**：双击仓库根目录 `start_alpha.bat`
  - 自动静默拉起 NapCat、无黑框后台守护进程（Supervisor + MUAI）；如本机已构建 `Desktop/` 可执行文件则同时后台拉起桌宠，否则仅保持后台常驻并打印 `Desktop/` 启动指引；
  - **关闭桌宠窗口不会停止后台 MUAI 核心与 Supervisor**。
- **彻底停止**：双击仓库根目录 `stop_alpha.bat`，按序安全关闭 `Desktop 桌宠 → MUAI+Supervisor → NapCat`。
- **独立运行 / 构建 `Desktop/`（Windows 10/11）**：
  ```bash
  # 1. 在仓库根目录安装前端依赖并执行离线自检
  npm.cmd --prefix Desktop install
  npm.cmd --prefix Desktop run check

  # 2. （可选）离线导入本机外置 MIT 动作素材包（原片不入 Git；装有 ffmpeg 自动烘焙归一化 WebP 雪碧图，未装自动直通 webm）
  python Desktop/scripts/import_asset_pack.py --source <pack_dir> --pack-id catgirl_default --mode auto --tier full

  # 3. 正式构建桌宠（默认启用 custom-protocol 内嵌上一步生成的 Desktop/dist；产物位于 Desktop/src-tauri/target/release/muai-desktop.exe，构建后 start_alpha.bat 自动拉起）：
  cargo build --manifest-path Desktop/src-tauri/Cargo.toml --release
  # 如需前端热重载调试：先启动 npm.cmd --prefix Desktop run dev，再执行 cargo run --manifest-path Desktop/src-tauri/Cargo.toml --no-default-features
  ```
- **常用命令行管理**（在 `ChatRobot/` 下）：
  ```bash
  python tools/muai_ctl.py status
  python tools/muai_ctl.py restart
  ```

### 方式 B：经典终端模式（适合首次排错看实时日志）
- 双击仓库根目录 `start_all.bat`（或在 `ChatRobot/` 下运行 `python src/main.py`）；
- 安全停机：在控制台窗口按 **`Ctrl+C`** 等待数据库落盘后退出。

---

## 5. 可选进阶配置

1. **自定义人设、提示词与表情包分桶**：详见同目录 [PERSONA_AND_PROMPTS_GUIDE.md](./PERSONA_AND_PROMPTS_GUIDE.md)（改完人设记得重跑 `python tools/reseal_persona.py`）。
2. **接入 B 站视频阅读 / 评论区外设**：
   - 请务必使用 **B 站独立小号**，在 `ChatRobot/` 运行扫码登录：
     ```bash
     python tools/bili_login.py
     ```
   - 默认只开启视频链接阅读（`ENABLE_VIDEO_WATCHER=true`），评论区外设默认关闭且锁定演练模式（`ENABLE_BILIBILI_ADAPTER=false`、`BILI_DRY_RUN=true`）；实弹模式下所有发评仍强制经 QQ 侧人工审批（`/b站 待审`、`/b站 通过 <ID>`）。
3. **独立本地 Token 预算门禁（默认开启，支持热重载）**：
   - 程序内置本地日历日 Token 预算计数器（独立于可选 `TokenLedger`），默认按 `后台任务 → 群聊 → 主人私聊` 顺序确定性降级，防止后台任务耗尽主人对话额度；可在 `.env` 中按需调整以下 4 项（保存即生效）：
     ```env
     TOKEN_BUDGET_DAILY_LIMIT=100000
     TOKEN_BUDGET_OWNER_RESERVE=20000
     TOKEN_BUDGET_INPUT_RESERVE=2048
     TOKEN_BUDGET_MAX_CALL_RESERVATION=8192
     ```
   - 注意：`TOKEN_BUDGET_OWNER_RESERVE` 不能大于 `TOKEN_BUDGET_DAILY_LIMIT`，否则配置将触发 fail-closed 保护并暂停全部模型调用（可通过 `python tools/doctor.py` 立即发现）。
4. **导入本地攻略知识库**：将 `.md` / `.txt` / `.pdf` 攻略放入 `ChatRobot/knowledge/`，在 QQ 发 `暮暮 /更新知识库` 即可增量建立向量索引。

---

## 6. 首启常见问题速查

| 现象 | 排查方向 |
| :--- | :--- |
| 启动前想一键排查环境/配置 | 在 `ChatRobot/` 运行 `python tools/doctor.py`（默认离线只读，不修改任何数据库或日志；排查网络连接时再加 `--live`） |
| 提示「检测到已有另一个实例正在运行」 | 防双开锁 `runtime/bot.lock` 生效；先用 `stop_alpha.bat` 或关闭旧终端后再启动 |
| 连不上 NapCat / 收不到消息 | 核对 NapCat 是否开启 OneBot v11 正向 WS 且端口与 `NAPCAT_WS_URL`、`NAPCAT_ACCESS_TOKEN` 一致 |
| 群里说话没反应 | 确认群号已加入 `.env` 的 `ALLOWED_GROUPS`；先用 `@机器人 /状态` 或 `暮暮 /帮助` 验证链路 |
| Gemini 请求超时或报错 | 检查 `GEMINI_API_KEY` 与 `HTTP_PROXY`/`HTTPS_PROXY`，详细错误见 `ChatRobot/logs/error.log` 与 `llm_errors.log` |
| 需要看更完整的指令与运维说明 | 参阅 [ChatRobot/README.md](../../ChatRobot/README.md) |
