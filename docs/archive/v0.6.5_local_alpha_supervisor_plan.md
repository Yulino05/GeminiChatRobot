# MUAI Local Alpha：Supervisor、配置编辑与 Codex 控制插件支线计划

> **目标形态**：本地源码先行版，不打包 `.exe`。
> **运行目标**：宿主无关的 Python Supervisor 独立托管 MUAI 主进程。独立启动器或 Windows Task Scheduler 负责关闭 Codex 后的持续运行；Codex、MCP 或 CLI 只作为后置薄客户端，通过本机 IPC 连接 Supervisor。
> **架构归属**：`ChatRobot/tools/`、必要的 `ChatRobot/src/main.py` 外部退出通道、本机 IPC 与进程生命周期管理。MUAI `core/`、SQLite 业务写入链路、风控、隐私膜和状态机保持不变。
> **一句话定位**：先交付一个可长期本地运行、可安全编辑现有 `.env`、可以替代命令行启停的 Python Alpha，不引入 `.exe`、新数据库 schema 或远程服务。

> [!IMPORTANT]
> 执行本计划前，必须先通读仓库根目录 `AGENTS.md`，严格遵守四层解耦边界与全部跨模块硬契约。计划按 Phase 逐个交付，每个 Phase 完成后停下等待审查，不得跨阶段施工。

## 一、设计原则与红线

### 1.1 做什么

1. 使用独立 Python Supervisor 托管 MUAI 主进程。
2. 提供宿主无关的本机 IPC，让任意薄客户端查询状态、读取日志并发送启停、重启和健康检查命令。
3. 提供独立配置 Schema 和保注释 `ConfigEditor`，支持校验、备份、原子写入和重启提示。
4. 由独立启动器或 Windows Task Scheduler 负责持续运行，不把保活职责交给 Codex。
5. 将 Codex、MCP 或 CLI 接入后置为薄客户端，不让任何客户端直接操作 SQLite、实例目录或业务仓储。

### 1.2 绝不做什么

- 不打包 `.exe`，不引入安装程序，不注册 Windows 服务。
- 不新增数据库表、列、schema 版本或业务持久化键。
- 不修改 `src/core/` 的对话、状态、记忆、风控、隐私膜、适配器和后台任务语义。
- 不把 PySide6、Codex SDK 或插件宿主依赖导入 `core/`、`integrations/` 或 `adapters/common/`。
- 不让 Codex、MCP 或 CLI 客户端直接写 `.env`。配置写入统一经过 Supervisor 的配置编辑服务。
- 不访问公网，不上传日志，不读取真实生产凭证用于测试。
- 不自动迁移、删除或重命名用户配置键。用户点击保存属于明确操作，但仍须校验并保留备份。
- 不因 Codex 关闭而自动停止 Supervisor 或 MUAI，除非用户明确点击停止，或 Supervisor 达到崩溃重启上限。

### 1.3 进程边界

```text
Codex 控制插件
    │ 本机 IPC 客户端
    ▼
Python Supervisor（独立进程）
    │ 固定命令、独立进程组、stdout/stderr 管道
    ▼
MUAI Python 主进程
    │
    └── BotBrain / SQLite / 适配器 / 后台任务
```

- Supervisor 不持有业务状态，不直接写业务 SQLite。
- MUAI 主进程仍是业务数据库唯一写入者。
- 所有客户端只使用结构化 DTO，不传 SQL、Python 表达式、Cookie 或 API Key。
- Supervisor 和 MUAI 的进程间关系可以使用由 Supervisor 专门开启的 `--control-stdio` 控制管道，但不得依赖 Codex、MCP 或 CLI 的 stdin/stdout 生命周期。
- 关闭 Codex 后的保活由独立启动器或 Windows Task Scheduler 负责，不由客户端保证。

## 二、核心协议与数据契约

### 2.1 Supervisor 生命周期

Supervisor 维护以下状态：

```text
STOPPED → STARTING → RUNNING
RUNNING → STOPPING → STOPPED
RUNNING → CRASHED → RESTART_BACKOFF → STARTING
```

要求：

- 启动命令必须使用参数数组，禁止 `shell=True` 和字符串拼接执行。
- 子进程使用独立进程组，不能继承 Codex 的标准输入输出。
- 停止先发送优雅退出信号，等待有限时间后再强制结束。
- 自动重启必须有次数上限和退避间隔。连续崩溃达到上限后进入 `CRASHED`，等待用户操作。
- 记录退出码、启动时间、停止原因和脱敏错误摘要。
- Supervisor 关闭时先停止 MUAI，再关闭 IPC，不得反向中断正在处理的业务事务。

### 2.2 本机 IPC

Alpha 使用宿主无关的标准库 HTTP/JSON 本机协议：

- 使用 `http.server.ThreadingHTTPServer` + `BaseHTTPRequestHandler`，在独立守护线程绑定 `("127.0.0.1", 0)`；
- 统一使用 `POST /rpc`，请求体包含 `protocol_version`、`request_id`、`method` 和 `params`；
- 使用 `Authorization: Bearer <token>` 配合 `hmac.compare_digest()` 鉴权，禁止在 URL 查询参数中传 Token；
- 请求体上限为 64 KiB，单请求处理超时目标为 5 秒；
- 使用 `threading.RLock` 保护启停状态转换和幂等性；
- 每次 Supervisor 启动生成高熵随机 Token；
- 启动后原子写入 `runtime/supervisor_ipc.json` 发现文件，至少包含 `pid`、`host`、`port`、`token` 和 `protocol_version`；
- 发现文件纳入 `.gitignore`，Supervisor 正常退出时清理，异常退出时下次启动校验 PID 并覆盖；
- Token 不写入业务数据库，不写入普通日志；
- IPC 请求必须包含协议版本、请求 ID 和操作名；
- 响应必须区分成功值、用户输入错误、Supervisor 错误和 MUAI 子进程错误。

最低操作集合：

| 操作 | 说明 |
| :--- | :--- |
| `get_status` | 返回 Supervisor 与 MUAI 的运行状态、PID、启动时间和最近退出码 |
| `start` | 启动 MUAI，已运行时幂等返回 |
| `stop` | 优雅停止 MUAI，已停止时幂等返回 |
| `restart` | 保存后的配置生效重启 |
| `get_logs` | 获取有界的脱敏日志片段 |
| `get_config_schema` | 返回配置分组、类型、范围、敏感标记和生效方式 |
| `read_config` | 返回脱敏后的当前配置 |
| `validate_config` | 只校验，不写入文件 |
| `save_config` | 经校验、备份和原子替换后写入配置 |
| `health_check` | 返回数据库、配置、模型和进程健康摘要 |

`read_config` 和 `get_config_schema` 合并为客户端可调用的 `config.get`，`save_config` 对外命名为 `config.update`。`config.update` 必须返回 `restart_required`，运行状态必须暴露 `pending_restart`。修改任何需重启字段后，`pending_restart=true`，执行成功的 `restart` 后清零。

发现文件清理和残留处理必须满足：

- POSIX 使用 `os.open(..., 0o600)` 写临时文件后再 `os.replace()`；Windows 不调用 `icacls`，依靠本机回环、32 字节高熵 Token 和 `.gitignore` 保护。
- 启动发现既有文件时，不能只看 PID。必须读取其中的 `port` 和 `token`，以 500ms 短超时调用 `status` 探活并校验返回 `pid` 一致。探活成功则拒绝双开，探活失败或文件损坏则视为残留并原子覆盖。
- 正常退出删除发现文件前，必须再次校验磁盘文件中的 `pid` 和 `token` 与当前实例一致。

### 2.3 配置 Schema 与 `.env` 编辑

Alpha 不新增 `.env` 配置键。Schema 只描述现有键，并以当前 `.env.example` 与 `src/core/config.py` 的实际解析契约为准。

每个配置项至少包含：

```text
key
group
value_type
default
allowed_range_or_values
secret
restart_required
hot_reload_supported
```

配置写入必须满足：

1. 只允许写入已登记且当前配置层支持的键。
2. 保留原有注释、空行、键顺序和未识别行。
3. 保存前生成同目录 `.env.bak`，备份失败则拒绝写入。
4. 先写临时文件并 `fsync`，再使用原子替换。
5. 值中禁止换行，敏感值不进入日志、错误消息和诊断包。
6. 写入后只提示“需要重启”或调用已经存在的热重载契约，不擅自扩展热重载范围。
7. 不自动删除退役键，不自动改写用户未编辑的键。

本支线不新增配置键，因此配置表只登记已有键的展示和校验能力。若执行 Agent 发现现有解析契约无法安全生成 Schema，必须在 Phase 0 停下报告，不得在桌面层复制一套不一致的配置默认值。

第一批 Alpha 白名单已经确认，共 15 个现役键，分为三档：

1. 敏感且需重启：`NAPCAT_ACCESS_TOKEN`、`GEMINI_API_KEY`。
2. 非敏感但需重启：`NAPCAT_WS_URL`、`LLM_PROVIDER`、`GEMINI_MODEL`、`ENABLE_BILIBILI_ADAPTER`、`BILI_DRY_RUN`。
3. 可热重载：`GROUP_COOLDOWN_SECONDS`、`DIRECT_COOLDOWN_SECONDS`、`MESSAGE_DEBOUNCE_SECONDS`、`ENABLE_SATIETY`、`SATIETY_DECAY_PER_HOUR`、`DIRECT_LISTEN_WINDOW_SECONDS`、`ENABLE_INTERACTION_TELEMETRY`、`TELEMETRY_TTL_DAYS`。

数据库路径、内部迁移/兼容键和已退役配置键明确排除。若当前配置事实无法安全归类，拒绝把该键加入 Alpha 白名单。

额外校验约束：`NAPCAT_WS_URL` 必须是 `ws://` 或 `wss://` 且包含非空主机名；敏感字段只返回 `is_sensitive`、`has_value` 和脱敏掩码，禁止把掩码占位符写回 `.env`，未提交的键保持不变。

## 三、实现边界与目标文件

候选文件名由执行 Agent 在 Phase 0 最终确认，建议范围如下：

```text
ChatRobot/tools/muai_supervisor.py
ChatRobot/tools/muai_plugin_bridge.py
ChatRobot/src/supervisor/（仅在确有必要时）
ChatRobot/tests/modules/test_muai_supervisor.py
ChatRobot/tests/modules/test_muai_config_editor.py
ChatRobot/tests/modules/test_muai_plugin_bridge.py
docs/future/local_alpha_supervisor_plan.md
```

Codex 宿主插件的 manifest 和 UI 文件若必须放在仓库外，需在 Phase 0 记录其安装位置、宿主 API 版本和卸载方式。仓库内只保留可复用的协议、桥接和离线测试，不把未经确认的 Codex 私有 API 写入核心模块。

明确禁止触碰：

```text
ChatRobot/src/core/**
ChatRobot/src/adapters/**
ChatRobot/src/integrations/**
ChatRobot/src/skills/**
ChatRobot/src/actions/**
ChatRobot/instances/**
ChatRobot/runtime/**（业务运行数据禁止触碰，`runtime/supervisor_ipc.json` 及其临时文件为本支线唯一允许的 Supervisor 控制元数据例外）
ChatRobot/logs/**
ChatRobot/personas/**
ChatRobot/.env
ChatRobot/.env.example
```

若必须修改 `.env.example` 或核心配置契约，必须停在当前 Phase，单独报告影响，不能在 Alpha 计划内顺手修改。

## 四、分步施工清单

### Phase 0：宿主能力与基线审计

**允许修改**：无。只读审计和计划补充。

**动作**：

1. 将 Codex 插件 SDK、manifest、脱离宿主保活和 Task Scheduler 调用能力登记为后置薄客户端阶段的可选验证项，不把它们作为宿主无关底座的准出阻塞条件。
2. 审计现有主程序启动入口、停止信号、stdout/stderr 输出和退出码。
3. 审计 `.env.example` 与 `src/core/config.py` 的键、默认值、范围和热重载行为，记录无法自动生成 Schema 的项。
4. 执行当前标准离线基线：`python tools/verify_offline.py`、`python -m unittest discover -s tests -v`。

**验收**：形成启动命令、现有停止收口、配置 Schema 来源和宿主无关底座准入记录。准入条件是：已确认 `ChatRobot/src/main.py` 的启动入口和退出收口位置，已确认配置事实来源，离线基线 369 项起通过且 `verify_offline.py` 退出码为 0，且没有发现必须依赖 Codex 才能实现 Supervisor 的技术条件。

**停顿审查点**：完成宿主无关底座准入记录后停下。Codex 宿主能力未确认不阻塞 Phase 1，后置薄客户端阶段不得提前施工。

### Phase 1：宿主无关底座

**允许修改**：`ChatRobot/src/main.py`；新增 Supervisor、IPC、配置 Schema、`ConfigEditor` 文件及其新测试。不得修改 `ChatRobot/src/core/config.py` 的既有 `Config.update_env_key()` 实现。

#### 子模块 A：Windows 优雅退出协议与 Supervisor 托管

- 为 `ChatRobot/src/main.py` 设计显式外部优雅退出通道。禁止依赖 Windows `CTRL_C_EVENT` 或 `KeyboardInterrupt`，避免控制台进程组误伤。Supervisor 启动主进程时传入 `--control-stdio`，仅在该显式开关下启用专控 stdin 管道，读取单行 JSON 指令，例如 `{"op":"shutdown"}\n`，由轻量守护线程通过 `loop.call_soon_threadsafe(stop_event.set)` 通知事件循环收口。该管道只经 `stdin` 接收单行 JSON，不向 `stdout` 写控制回包，`stdout` / `stderr` 始终保持纯日志流。手动执行 `python src/main.py` 时不启用该通道。
- 先检查既有单测是否断言四个 `restart_required` 键的热重载行为。若无冲突，运行期 `.env` mtime 变化不得重新应用 `GEMINI_API_KEY`、`GEMINI_MODEL`、`ENABLE_BILIBILI_ADAPTER`、`BILI_DRY_RUN`，它们只在启动强制加载分支生效。若存在既有兼容断言，受管模式使用 `MUAI_FREEZE_RESTART_KEYS=1` 冻结这些键，手动运行路径保持原有行为。
- 停止指令必须触发事件循环有序收口，复用现有适配器关闭、`brain.shutdown()` 和 `SingleInstanceLock` 释放逻辑。
- Supervisor 维护生命周期状态、宽限期和超时强杀兜底。固定命令使用参数数组，子进程使用独立进程组。
- 暴露最小本机回环控制接口，绑定 `127.0.0.1` 随机端口并使用本地鉴权令牌。接口支持 `status`、`start`、`stop`、`restart`、`config.get`、`config.update` 和有界日志读取。
- 实现 stdout/stderr 有界读取、脱敏日志缓存、崩溃检测、有限次自动重启和退避。
- 崩溃策略为 10 分钟滑动窗口最多 5 次，退避为 `2s → 4s → 8s → 16s → 30s`，上限 60 秒。主进程稳定运行满 60 秒后清零连续崩溃计数，超过上限进入 `FAILED`，停止自动拉起。停止宽限期为 10 秒。
- Windows 使用 `creationflags=subprocess.CREATE_NEW_PROCESS_GROUP`，非 Windows 环境必须通过 `sys.platform == "win32"` 分支隔离该常量。超时强杀按平台选择进程树终止方式，不能让 Linux 离线 CI 引用不存在的 Windows 常量。

#### 子模块 B：独立安全配置编辑层

- 保留 `ChatRobot/src/core/config.py` 中的 `Config.update_env_key()`，不以 Alpha 配置编辑器替代或改造既有内部调用。
- 新增独立配置 Schema 与 `ConfigEditor`。未注册键拒绝写入，类型和值域校验失败时不写文件。
- 标记敏感字段并脱敏读取，不向前端或客户端回传明文密钥。
- 写入前生成 `.env.bak`，再通过临时文件和 `os.replace()` 原子替换。
- 保留 `.env` 原有注释、空行和未编辑行，并使用自动化测试验证。
- 明确区分可热重载字段和需重启字段。写入 `restart_required` 字段时不自动调用 `reload_if_changed()`，只返回需重启状态标记。
- Supervisor 维护 `pending_restart` 状态。必须核对主进程是否存在按 `.env` 修改时间自动触发 `reload_if_changed()` 的轮询，避免需重启字段被主进程悄悄热重载一半。若现有轮询无法按字段区分，Alpha 对需重启字段必须以重启为唯一生效路径并在验收中留证。

**验收**：

- 使用 `tempfile.TemporaryDirectory` 和假的子进程完成启动、停止、优雅退出、超时强杀、崩溃、重启上限和日志有界测试。
- 验证停止路径不依赖 `CTRL_C_EVENT` 或 `KeyboardInterrupt`，并验证适配器关闭、`brain.shutdown()` 和实例锁释放顺序未被破坏。
- 验证 `status`、`start`、`stop`、`restart` 和日志读取的本机鉴权、幂等性、错误响应和长度限制。
- 验证 `config.get` 和 `config.update` 的白名单校验、脱敏读取、`restart_required` 返回值、`pending_restart` 设置与重启清零。
- 验证配置白名单、类型和值域、敏感字段脱敏、`.env.bak`、原子替换、注释保留、未编辑行保留和 `restart_required` 语义。
- 验证 `NAPCAT_WS_URL` 的 `ws://` / `wss://` scheme 和非空主机名校验，验证敏感字段掩码不会回写到 `.env`。
- 不启动真实 MUAI，不访问真实网络、LLM、WebSocket、生产数据库或真实 `.env`。

**停顿审查点**：提交进程树、退出码、显式退出协议、崩溃恢复、IPC 鉴权和配置编辑差异证据后停下。

### Phase 2：独立启动器与本地长期运行

**允许修改**：独立启动器、Windows Task Scheduler 注册/移除脚本及对应测试和文档。不得修改 MUAI 核心链路。

**动作**：

- 在不打包 `.exe` 的前提下，提供独立启动入口（如 `ChatRobot/tools/muai_launcher.py`），使 Supervisor 不依赖 Codex 或任何终端常驻。
- Windows 无控制台常驻启动优先使用 `pythonw.exe` 或 `CREATE_NO_WINDOW` / `DETACHED_PROCESS`，并将 Supervisor 启动期 stderr/异常落盘到独立启动日志（如 `logs/supervisor_boot.log`），避免无黑框模式下静默失败。
- 可选注册 Windows Task Scheduler（固定任务名如 `MUAI-Local-Alpha-Supervisor`），支持登录后启动、停止、移除、状态查询与 `--dry-run` 预览。停止操作优先通过 `runtime/supervisor_ipc.json` 触发优雅收口，不直接 `schtasks /End` 绕过 10 秒宽限期。
- 保持 Phase 1 的 Python 直接运行路径可用，系统级副作用必须显式执行；单元测试层仅测命令构造与 mock 执行，严禁在 `unittest` 中调用真实 `schtasks`。

**验收**：演练终端/客户端未启动或已关闭时 Supervisor 仍可启动和托管 MUAI。启动器防双开、优雅停止、任务注册/移除和失败恢复均有 100% 离线单测覆盖或脱敏手工证据。

**停顿审查点**：提交启动器与计划任务脚本的命令参数、幂等启停/注册/移除单测和离线验收结果后停下。

### Phase 3：宿主无关可复用薄客户端（IPC Client + CLI + MCP Bridge）

**允许修改**：薄客户端核心库、CLI 入口、标准 MCP 桥接文件及对应测试（如 `ChatRobot/tools/muai_ipc_client.py`、`ChatRobot/tools/muai_ctl.py`、`ChatRobot/tools/muai_mcp_bridge.py`）。不得修改 Supervisor 协议，不得把宿主依赖引入核心层。

**动作**：

- 封装宿主无关的纯标准库 IPC Client，自动读取 `runtime/supervisor_ipc.json` 发现文件并携带 `Authorization: Bearer <token>`，统一支持 `status`、`start`、`stop`、`restart`、`logs`、`config.get`、`config.update` 和 `health_check`。
- 提供统一 CLI（`muai_ctl.py`）支持人类可读与 `--json` 输出，便于终端运维、脚本自动化与跨宿主复用。
- 提供标准 MCP stdio 桥接（`muai_mcp_bridge.py`），将上述只读/控制操作暴露为结构化 MCP 工具，使 Antigravity、Codex 或任意标准 MCP 宿主均可直接接入，不写死任何单一宿主私有 API。
- 断开、发现文件缺失/过期、超时和 MUAI 崩溃时返回可判定结构化错误码，不阻塞 Supervisor，也不在客户端本地直接读写 `.env` 或 SQLite。

**验收**：用真实临时 Supervisor 与假的 MUAI 子进程完成一条跨模块串联测试。验证客户端断开后 Supervisor 仍运行，重新连接能读取正确状态，且 CLI 与 MCP 桥接均复用同一套 IPC Client 逻辑。

**停顿审查点**：提交 IPC DTO、错误码、CLI/MCP 复用结构和重连证据后停下。

### Phase 4：Alpha 控制面板接入

**允许修改**：Codex 插件 UI/manifest、桥接模块和新测试。禁止修改 MUAI 核心链路。

**页面范围**：

1. 总控与状态
2. 实时日志
3. 配置中心
4. 记忆审批入口（仅调用已有确定性审批能力，若当前能力不存在则显示未实现）
5. 时间线与自检摘要

**验收**：面板可以启动、停止、重启 Supervisor 托管的 MUAI，可以保存合法配置并提示重启，可以显示脱敏日志和健康状态。关闭 Codex 后，Supervisor 进程和 MUAI 子进程继续运行。

**停顿审查点**：提交 Alpha 手工验收记录后停下，不自动扩展为完整桌面客户端。

### Phase 5：本地长期运行演练

**允许修改**：Alpha 测试、文档和本地演练证据。不得打包 `.exe`，不得注册系统服务。

**动作**：

- 演练 Codex 关闭后 MUAI 持续运行。
- 演练 Codex 重新打开后的重连。
- 演练配置保存、备份、重启和失败回滚。
- 演练 MUAI 崩溃、Supervisor 重启上限和人工恢复。
- 记录进程树、日志、退出码和工作区变更。

**验收**：连续本地运行达到计划设定时长，重启和重连无孤儿进程、无双重 Supervisor、无业务数据库并发写入异常。所有证据脱敏。

**停顿审查点**：完成后由维护者决定是否纳入 v0.8.0 主线或继续作为独立支线。

## 五、测试与验收要求

### 5.1 新增测试

测试必须能被 `unittest` 发现，且 100% 离线：

- Supervisor 启停、崩溃、退避、重启上限和孤儿进程清理
- stdout/stderr 有界缓存和敏感信息脱敏
- 配置 Schema 校验和未知键拒绝
- `.env` 注释、顺序和未编辑行保持不变
- `.env.bak`、临时文件、原子替换和失败回滚
- IPC Token、协议版本、请求 ID、长度限制和幂等操作
- Codex 断开后 Supervisor 继续运行，重新连接状态一致
- 真实临时目录中的 Supervisor + IPC + 假 MUAI 跨模块串联

### 5.2 标准命令

在 `ChatRobot/` 目录执行：

```powershell
python -m unittest discover -s tests -v
python -m ruff check <本轮修改的 Python 文件>
python -m mypy --explicit-package-bases --follow-imports=skip <本轮修改的 Python 文件>
python tools/verify_offline.py
git diff --name-only
```

未安装的 ruff 或 mypy 必须明确记为“未执行”，不能标记为通过。测试不得调用真实外网、LLM、WebSocket、生产数据库或真实 `.env`。

### 5.3 Alpha 完成条件

1. Supervisor、配置编辑器、IPC 和 Codex 控制桥均有可重复的离线测试。
2. Codex 关闭后 Supervisor 和 MUAI 仍可运行，重新打开后能够重连。
3. 配置保存保留注释和未编辑行，备份与原子替换失败时不损坏原文件。
4. 连续崩溃不会无限重启。
5. `git diff --name-only` 不含核心业务模块、真实 `.env`、生产数据库、`instances/`、`runtime/`、`logs/` 或人设正文。
6. 不打包 `.exe`，不新增 schema，不改变 MUAI 核心链路。

## 六、回滚与后续关系

- Alpha 只新增独立工具、桥接、测试和文档，回滚时删除这些新增文件即可。
- 不修改业务数据库，不需要迁移或恢复脚本。
- 若 Codex 宿主能力不足，保留 Supervisor 和 IPC，另行提供独立本地控制器，不强行侵入核心。
- 若配置 Schema 无法从既有事实来源安全生成，停止配置中心施工，只保留只读状态和日志控制面板。
- Alpha 稳定后，在 `docs/ROADMAP.md` 的 v0.8.0 计划中登记正式桌面控制台范围，并在独立计划验收后再决定是否打包 `.exe`。
