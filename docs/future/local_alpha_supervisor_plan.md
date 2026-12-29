# MUAI Local Alpha：Supervisor、配置编辑与 Codex 控制插件支线计划

> **目标形态**：本地源码先行版，不打包 `.exe`。
> **运行目标**：Codex 插件提供控制面板，Python Supervisor 独立托管 MUAI 主进程。关闭 Codex 后，Supervisor 和 MUAI 继续运行；重新打开 Codex 后，插件重新连接现有 Supervisor。
> **架构归属**：`ChatRobot/tools/`、可选的独立桌面/插件桥接目录、本机 IPC 与进程生命周期管理。MUAI `core/`、SQLite 业务写入链路、风控、隐私膜和状态机保持不变。
> **一句话定位**：先交付一个可长期本地运行、可安全编辑现有 `.env`、可以替代命令行启停的 Python Alpha，不引入 `.exe`、新数据库 schema 或远程服务。

> [!IMPORTANT]
> 执行本计划前，必须先通读仓库根目录 `AGENTS.md`，严格遵守四层解耦边界与全部跨模块硬契约。计划按 Phase 逐个交付，每个 Phase 完成后停下等待审查，不得跨阶段施工。

## 一、设计原则与红线

### 1.1 做什么

1. 使用独立 Python Supervisor 托管 MUAI 主进程。
2. 提供本机 IPC，让 Codex 控制插件查询状态、读取日志并发送启停/重启/健康检查命令。
3. 提供配置 Schema 和保注释配置编辑器，支持校验、备份、原子写入和重启提示。
4. 将 Codex 插件作为控制面，不让插件直接操作 SQLite、实例目录或业务仓储。
5. 允许 MUAI 在 Codex 关闭后继续运行，Codex 重新打开时可以重新连接。

### 1.2 绝不做什么

- 不打包 `.exe`，不引入安装程序，不注册 Windows 服务。
- 不新增数据库表、列、schema 版本或业务持久化键。
- 不修改 `src/core/` 的对话、状态、记忆、风控、隐私膜、适配器和后台任务语义。
- 不把 PySide6、Codex SDK 或插件宿主依赖导入 `core/`、`integrations/` 或 `adapters/common/`。
- 不让 Codex 插件直接写 `.env`。配置写入统一经过 Supervisor 的配置编辑服务。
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
- Codex 插件只使用结构化 DTO，不传 SQL、Python 表达式、Cookie 或 API Key。
- Supervisor 和 MUAI 的进程间关系不得依赖 Codex 的 stdin/stdout 生命周期。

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

Alpha 需要定义一套与宿主无关的本机协议。实现方式由执行 Agent 在 Phase 0 审计后选择：

- Windows 优先可使用 Named Pipe；
- 跨平台基础实现可使用 `127.0.0.1` 随机端口；
- 每次 Supervisor 启动生成高熵随机 Token；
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
ChatRobot/runtime/**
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

1. 确认 Codex 插件能够启动脱离宿主生命周期的本地进程，或确认可以调用 Windows Task Scheduler。
2. 确认插件 manifest、控制面板 UI、消息通道和权限模型的实际 API。未确认的 API 不得写死。
3. 审计现有主程序启动入口、停止信号、stdout/stderr 输出和退出码。
4. 审计 `.env.example` 与 `src/core/config.py` 的键、默认值、范围和热重载行为，记录无法自动生成 Schema 的项。
5. 执行当前标准离线基线：`python tools/verify_offline.py`、`python -m unittest discover -s tests -v`。

**验收**：形成宿主能力矩阵、启动命令、停止协议、配置 Schema 来源和不可行项清单。

**停顿审查点**：如果 Codex 无法托管脱离宿主的本地进程，停止并改用“独立 Supervisor + Codex 连接器”方案，不进入 Phase 1。

### Phase 1：Supervisor 最小进程托管

**允许修改**：仅新增 Supervisor 文件及其新测试。

**动作**：

- 实现固定命令启动、优雅停止、重启和退出码记录。
- 实现 stdout/stderr 有界读取和脱敏日志缓存。
- 实现崩溃检测、有限次自动重启和退避。
- 不接入 Codex UI，不接触业务 SQLite。

**验收**：使用 `tempfile.TemporaryDirectory` 和假的子进程命令完成启动、停止、崩溃、重启上限和日志有界测试。不得启动真实 MUAI、真实网络或真实 WebSocket。

**停顿审查点**：提交进程树、退出码、崩溃恢复和日志脱敏证据后停下。

### Phase 2：配置 Schema 与安全编辑器

**允许修改**：新增配置 Schema/编辑器文件及其测试。不得修改核心配置文件和 `.env.example`。

**动作**：

- 从已确认的配置事实来源生成或读取 Schema。
- 实现保注释解析、类型校验、敏感字段处理、`.env.bak`、临时文件和原子替换。
- 校验失败时不写文件。
- 备份失败时不写文件。
- 证明未编辑的行字节内容保持不变，除被编辑键外不改动其它配置。

**验收**：覆盖非法键、非法范围、换行注入、敏感值日志泄漏、备份失败、原子替换失败和重复保存幂等。测试只使用临时目录，不能读取或写入真实 `.env`。

**停顿审查点**：提交配置差异样例和敏感信息扫描结果后停下。

### Phase 3：本机 IPC 与 Codex 控制桥

**允许修改**：新增 IPC、桥接模块和对应测试。Codex 宿主文件只在 Phase 0 已确认安装位置后按宿主要求新增。

**动作**：

- 实现 `get_status`、启停、重启、日志、配置校验/保存和健康检查。
- 校验协议版本、请求 ID、Token 和输入长度。
- 对重复启停请求保持幂等。
- 断开、超时和 MUAI 崩溃时返回可判定错误，不阻塞 Supervisor。

**验收**：用真实临时 Supervisor 与假的 MUAI 子进程完成一条跨模块串联测试。验证 Codex 客户端断开后 Supervisor 仍运行，重新连接能读取正确状态。

**停顿审查点**：提交 IPC DTO、错误码和重连证据后停下。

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
