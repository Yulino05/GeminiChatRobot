# MUAI 初次部署指南（First-Time Deployment）

> 面向首次克隆本仓库的用户，按以下 6 步即可从零完成配置、封存实例并稳定启动（当前基线：**v0.7.0 · schema v8**）。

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
- **不需要手动建数据库**：首次启动程序时会自动创建 `instances/mumu_main/memory.db`（schema v8），详细表结构见 [../DATABASE_SCHEMA.md](../DATABASE_SCHEMA.md)。

---

## 4. 启动与停止

### 方式 A：无黑框后台常驻 + 本机控制面板（推荐）
- **启动**：双击仓库根目录 `start_alpha.bat`
  - 自动静默拉起 NapCat、无黑框后台守护进程（Supervisor + MUAI）并打开「星光陪伴」本机控制面板（`http://127.0.0.1:8765`）；
  - 关闭浏览器页面**不会**停止后台机器人。
- **彻底停止**：双击仓库根目录 `stop_alpha.bat`，按序安全关闭控制面板 → MUAI/Supervisor → NapCat。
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
3. **导入本地攻略知识库**：将 `.md` / `.txt` / `.pdf` 攻略放入 `ChatRobot/knowledge/`，在 QQ 发 `暮暮 /更新知识库` 即可增量建立向量索引。

---

## 6. 首启常见问题速查

| 现象 | 排查方向 |
| :--- | :--- |
| 提示「检测到已有另一个实例正在运行」 | 防双开锁 `runtime/bot.lock` 生效；先用 `stop_alpha.bat` 或关闭旧终端后再启动 |
| 连不上 NapCat / 收不到消息 | 核对 NapCat 是否开启 OneBot v11 正向 WS 且端口与 `NAPCAT_WS_URL`、`NAPCAT_ACCESS_TOKEN` 一致 |
| 群里说话没反应 | 确认群号已加入 `.env` 的 `ALLOWED_GROUPS`；先用 `@机器人 /状态` 或 `暮暮 /帮助` 验证链路 |
| Gemini 请求超时或报错 | 检查 `GEMINI_API_KEY` 与 `HTTP_PROXY`/`HTTPS_PROXY`，详细错误见 `ChatRobot/logs/error.log` 与 `llm_errors.log` |
| 需要看更完整的指令与运维说明 | 参阅 [ChatRobot/README.md](../../ChatRobot/README.md) |
