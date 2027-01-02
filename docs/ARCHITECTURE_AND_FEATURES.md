# MUAI 当前模块架构、主线程关系与功能全景汇报（v0.8.0 基线）

> **统计基线**：`v0.8.0`（`v0.8` 纪元 · Echo 首版已发布基线：仓库根目录独立 `Desktop/` Tauri v2 Windows 陪伴桌宠（纯 2 窗：`432×344` 桌宠 + `444×428` 6-Tab 星轨控制中心，105/106 动作全激活 + 0-Token 打字机气泡 + 0-Token 轻番茄钟 + 8 维情绪实时强度只读透视）、`src/adapters/desktop/` `127.0.0.1` Bearer 头鉴权桥接、外置 MIT 素材并行归一化烘焙工具，以及旧 `tools/alpha_panel/` 正式退役；主库 schema 维持 **`v10`** 零迁移；**897 项** Python 离线单测 + **57 项** Desktop 前端 Vitest 单测 + **34 项** Desktop Rust 单测全通过，全仓 `mypy src` **146 源文件 0 错误**）
>
> **文档用途**：盘点当前仓库所有已落地模块、与主线程/事件循环的执行关系及全部功能现状，供维护者评审与路线图调整参考。

---

## 一、运行期进程与主线程拓扑

MUAI 业务本体（`ChatRobot/src/main.py`）采用 **单进程 + 主线程 `asyncio` 单事件循环** 架构；仅在受管模式下起 1 条极轻量守护线程监听 `stdin` 停机信号，将重磁盘/CPU 操作通过 `asyncio.to_thread` 下沉到默认线程池；当开启可选本地轻量感知插件（`ENABLE_LOCAL_PERCEPTION=true`）时，在首次推理时**懒创建** 1 条专用受控单 worker 推理线程 `muai-local-onnx`（ONNX `1–2` CPU 线程硬限、有界在途上限、超时取消令牌、熔断与空闲自动卸载），默认关闭时 0 线程、0 MB 额外内存。外围运维与协议端均以独立进程通过本机回环（`127.0.0.1`）解耦通信。

```mermaid
flowchart TB
  subgraph EXT["外部 / 独立外围进程（127.0.0.1 回环隔离）"]
    NAPCAT["NapCatQQ\n(OneBot v11 WS :3001)"]
    SUP["muai_supervisor.py\n(守护进程 + IPC Server)"]
    DESKTOP["Desktop/ Tauri v2 桌宠 & 控制中心\n(独立 Windows 进程 · bridge_proxy.rs\nBearer 头鉴权 · 零直连 SQLite/.env)"]
    CLI["muai_ctl.py / muai_mcp_bridge.py\n(CLI / MCP 薄客户端)"]
    DESKTOP -->|"HTTP JSON-RPC (Bearer)"| SUP
    CLI -->|"HTTP JSON-RPC"| SUP
  end

  subgraph MAIN["MUAI 主进程（ChatRobot/src/main.py）"]
    subgraph LOOP["主线程 MainThread（asyncio 单事件循环）"]
      QQ["QQAdapter + OneBotClient\n(WS 读循环 + 事件派发，仅依赖 AdapterHostPort)"]
      BILI["BilibiliAdapter\n(只读/评论轮询，仅依赖 AdapterHostPort)"]
      DBRIDGE["DesktopAdapter + DesktopBridgeServer\n(127.0.0.1 HTTP+WS · 仅依赖 DesktopBridgePorts)"]
      BRAIN["BotBrain + RuntimeContext + core/wiring.py\n(入站编排 / 会话锁 / 组合根装配)"]
      PIPE["TriggerPolicy + ReplyPipeline\n(四段认知管线: PerceptionFrame -> CognitionSnapshot\n+ AutoWebSearch -> 纯函数 ExpressionPlanner\n(8维情绪/自适应思考) -> Gate 2 + ExecutionGuard + PublishGate)"]
      SCHED["LearningScheduler + WakeProbe (45s)\n(SleepEpisode 统一离线追赶 / 2 态 Readiness Gate /\n主动分享 / 反思 / 巩固 / 浏览 / 感知维护)"]
      STATE["StateEngine (+ 8维情绪子内核) + GlobalAttentionTracker\n+ MemoryStore (SQLite v10)"]
      LLM["TokenBudget (单 claim fail-closed) -> ModelGateway\n-> ProviderRouter (8 能力矩阵 / 主备显式切换)"]
      PERC["LocalPerceptionManager\n(通用槽位 embedding + ocr，默认关闭)"]
    end

    STDIO["守护线程 muai-control-stdio\n(仅 --control-stdio 启用，阻塞读 stdin)"]
    POOL["asyncio.to_thread 默认线程池\n(图片压缩 / Base64 / 知识库读盘 / ffmpeg 抽帧)"]
    ONNX["受控单 worker 线程 muai-local-onnx\n(懒创建 / 1-2 CPU 线程 / 有界在途 / 超时取消 / 熔断 / 空闲卸载)"]
  end

  SUP -->|"stdin JSON shutdown"| STDIO
  STDIO -.->|"call_soon_threadsafe"| LOOP
  NAPCAT <-->|"WebSocket"| QQ
  DESKTOP <-->|"HTTP + WS (127.0.0.1 Bearer)"| DBRIDGE
  QQ --> BRAIN
  BILI --> BRAIN
  DBRIDGE --> BRAIN
  BRAIN --> PIPE
  BRAIN --> SCHED
  BRAIN --> PERC
  PIPE --> STATE
  PIPE --> LLM
  PIPE --> PERC
  SCHED --> STATE
  SCHED --> LLM
  SCHED --> PERC
  PERC -.->|"受控串行推理"| ONNX
  PIPE -.->|"重 I/O / CPU"| POOL
  SCHED -.->|"ffmpeg 抽帧"| POOL
```

---

## 二、各模块与主线程关系总表

| 模块 / 子系统 | 核心文件 | 执行载体 | 与主线程的关系 | 同步 / 并发保护机制 | 备注与阻塞风险 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **主入口与组合根** | `src/main.py`, `src/core/wiring.py`, `src/core/protocol.py` | 主线程 (`asyncio.run`) | 宿主入口；`core/wiring.py` 统一装配 `ActionRegistry` / `SkillRegistry` 并注入 `BotBrain`，驱动 `asyncio.gather` | 文件锁 `SingleInstanceLock` (`bot.lock` / `bot.pid`) | 启动/退出协调核心；`BotBrain` 兼容未显式传入时的默认装配 |
| **Supervisor 停机通道** | `src/main.py` (`_start_control_stdio`) | **独立守护线程** `muai-control-stdio` | 仅 `--control-stdio` 时启动；阻塞读 `stdin`，经 `loop.call_soon_threadsafe` 触发主循环 `stop_event` | 线程安全回调 `call_soon_threadsafe` | 零业务访问，不碰状态与数据库 |
| **QQ 协议与适配器** | `integrations/onebot_v11/*`, `integrations/napcat/*`, `adapters/qq/*` | 主线程协程 + `to_thread` | WS 读循环与事件派发在主循环协程运行；仅依赖 `core.protocol.AdapterHostPort` 窄接口与显式 `version_label_getter` / `on_connection_change(platform, connected)` 回调；`OneBotClient.call_api_detailed()` 与 `NapCatQQGateway.send_message_with_outcome()` 透传 `SENT`/`FAILED`/`UNCONFIRMED` 发送三态，正常关机降级 `INFO`、迟到 echo 脱敏日志、最大重连退避默认 `15.0s`（可配）；发送图片 Base64 编码切入 `to_thread` | `asyncio.Lock`（reader 启动锁） | 异步非阻塞；零 `core.brain` 导入（AST 守卫锁定） |
| **B 站协议与适配器** | `integrations/common/*`（含 `url_safety.py`）, `integrations/bilibili/*`, `adapters/bilibili/*`, `adapters/common/*` | 主线程协程 | `BilibiliAdapter.run_forever()` 在主循环轮询；仅依赖 `AdapterHostPort` 与显式注入的 `runtime_state_repo` / `sleep_hours`；`url_parser.py` 经零 `core` 依赖的 `integrations/common/url_safety.py` 对 `b23.tv` 短链执行域名后缀白名单、逐跳重定向复检与 `connect_tcp()` 层已校验公网 IP 钉死防 DNS Rebinding；统一识别 HTTP/API/凭证 429 限流并按类别冷却告警 | `asyncio.Lock`（`_send_lock`、只读轮询锁） | 默认关闭；429 与 412 熔断严格分离，零 `core` / `core.brain` 导入（AST 守卫锁定） |
| **核心大脑与运行时** | `core/brain.py`, `core/brain_dispatch.py`, `core/brain_runtime.py`, `core/runtime_context.py`, `core/lifecycle_wake.py`, `core/path_policy.py` | 主线程协程 | 入站总调度；`RuntimeContext` 集中承载四大协作者可变运行态、组合 `lifecycle: LifecycleRuntimeState`（平台无关 2 态 Readiness Gate、`wake_generation`、未外发任务取消表、一次性苏醒体感与 `SleepEpisode` 事实）并衔接跨重启调度恢复；`path_policy.py` 统一 Windows/Linux 路径与备份命名 | 按 `session_id` 维度的 `asyncio.Lock`（`session_locks`） | 同一会话严格串行，不同会话并发；四大协作者已清零对 `BotBrain` 私有运行态字段白盒直取 |
| **门控、节奏与防抖聚合** | `core/trigger_policy.py`, `core/pacing.py`, `core/listening_window.py`, `core/context_attention.py` | 主线程协程 / 同步纯计算 | 纯内存确定性计算；`MessageAggregator` 通过 `asyncio.create_task` 定时合并连发消息 | 无外部锁（单事件循环内原子） | 0 Token，微秒级无阻塞 |
| **四段认知管线、四源减法、自适应思考与自动联网搜索** | `core/cognition/*` (`perception.py`, `expression.py`, `stages.py`), `core/context_dedup.py`, `core/auto_web_search.py`, `core/reply_pipeline.py`, `core/reply_context.py`, `core/llm_context.py` | 主线程协程 / 纯函数 | 在会话锁内按「① 感知 `PerceptionFrame`（可选接入本地 OCR 截流与私域 24 候选深层记忆语义重排）→ ② 认知演化 `CognitionSnapshot`（含非公域私聊 `wake_hint`、主人私聊内存 8 维情绪推演与 `AutoWebSearchCoordinator` 0-Token 规则触发自动联网搜索；公域前置短路零私域/总结表查询、零情绪读写、零联网搜索；私域经纯计算 `context_dedup.py` 执行四源去重与可选语义近义去重，并预计算表情包向量）→ ③ 纯函数 `ExpressionPlanner` 产出不可变 `ExpressionPlan`（Gate 1 + `wake_hint` / `[此刻心情波动]` 唯一动态尾部出口 + `dynamic_tail_cue` 2048 字符硬边界 + 场景自适应 `thinking_level` + 1–6 句弹性篇幅/拆泡缩放/表情包桶有界偏置）→ ④ 二次公域门禁（Gate 2，复核并剥离违规私域字段与公域思考抬升）+ `track_pre_dispatch_task()` 包裹模型调用 + `ExecutionGuard` 工具门禁 + 结构化失败出口 + 发送三态 `SendStatus`（仅 `SENT` 写 `assistant` 记忆、核销 `wake_hint` 并窄字段落盘 8 维情绪，`UNCONFIRMED` 严禁重发）」单向串联 | 依赖外层会话 `asyncio.Lock` + 不可变/深层只读 DTO（`freeze_value` 冻结 `np.ndarray`） + `wake_generation` 代次校验 | I/O 全部异步 `await`；`ExpressionPlanner` 与 `context_dedup.py` 零可变/DB/ONNX 依赖；`llm_context.py` 零厂商 SDK 导入；`fixed_system_prefix` 字节零漂移 |
| **本地轻量感知可选两件套** | `core/perception/*` (`manifest.py`, `similarity.py`, `runtime.py`, `embedding.py`, `ocr.py`, `manager.py`) | 主线程协程 + **受控单 worker 线程 `muai-local-onnx`** | 统一受控 ONNX 轻量执行器承接通用 `embedding` 槽位（当前使用 `bge-base-zh-v1.5-int8` 768 维，进程内 2048 条纯内存 LRU）与通用 `ocr` 槽位（当前使用 `rapidocr-ppocrv6-small-onnx`，含 `CropRegion` 区域裁剪与云端视觉截流判定）；`similarity.py` 提供零 ONNX 纯向量 + 词面重叠自动回退共享匹配工具（`LocalTextMatcher`）；可选依赖仅在加载函数内延迟导入，默认关闭（0 线程、0 MB） | 单 worker `ThreadPoolExecutor(max_workers=1)` + `intra_op` 1..2 线程硬限 + 有界在途快拒 + 取消令牌与世代号防槽位泄漏 + 连续超时独立熔断 + 空闲自动卸载 + 有界 `aclose()` | 绝不阻塞主事件循环；缺失依赖/损坏清单/超时/熔断 100% 静默回退 `v0.7.3` 规则基线；绝不运行时自动联网下载权重 |
| **模型无关 Provider 组合层与独立预算** | `core/token_budget.py`, `core/llm.py` (`ModelGateway`), `core/llm_tasks/*`, `core/llm_providers/*` (`protocol.py`, `router.py`, `factory.py`, `gemini.py`, `openai_compat.py`) | 主线程协程 | 调用前经 `TokenBudget` 一次逻辑请求单 claim 预检（`background` → `group` → `owner_dm` 降级、缺仓储 fail-closed）；`ProviderRouter` 按 8 能力矩阵与 `(provider, capability)` 熔断器执行主备切换，成功单次结算、全败释放 claim | 幂等 `aclose()` + 单并发半开探针 + SQLite `BEGIN IMMEDIATE` claim 原子预留 | 不阻塞事件循环；全仓 `core/` 与 `actions/` 仅 `gemini.py` 允许导入 `google.genai`（AST 守卫锁定） |
| **单一状态机与 8 维情绪味道内核** | `core/persona/state.py`, `state_math.py`, `affect_flavors.py`, `cue_renderer.py`, `instance_manager.py` | 主线程同步调用 / 纯函数 | 由主循环直接同步调用计算与窄字段 SQLite 读写；纯计算无 I/O 的 `affect_flavors.py` 仅服务主人私聊（4 积极 + 4 消极、3 条声明式表驱动阶段链 + 单链互斥、`tanh` 软饱和、习惯化、告别闭合、低置信度护栏与只读 `offline_gap_detected` 消费），通过 `save_affect_flavors_json()` 窄字段原子更新 `global_state.affect_flavors_json` 绝不覆写其他水位或 `updated_at` | 底层共享 SQLite `threading.Lock` + 不可变快照 DTO | 单行轻量更新，耗时亚毫秒级；群聊与公域零读写 |
| **全局内存注意力** | `core/simulation/attention.py` | 主线程同步调用 | 跨会话非直呼插话概率/延迟标量调制，纯内存不落盘 | 单 `threading.Lock`（严禁锁内 I/O 或 `await`） | O(1) 内存计算，零阻塞 |
| **公域风控与引战内核** | `core/simulation/reducer.py`, `provocation.py` | 主线程同步调用 | 纯函数风控状态归约与 0 Token 引战词表评分 | 无状态纯函数 | 零 I/O，零阻塞 |
| **后台长期学习调度器** | `core/learning_scheduler.py`, `core/lifecycle_wake.py`, `persona/lifecycle.py`, `reflection.py`, `interests.py`, `profile_growth.py`, `owner_memory.py` | 主线程后台协程 (`create_task`) | 独立 45s `WakeProbe` 与启动旧心跳检测统一产出 `SleepEpisode` 并驱动离线追赶（`StateEngine.advance_time()` 15 分钟分段精力恢复、本地休眠巩固置 `local_ready=True`、递增 `wake_generation` 取消未外发任务）；心跳循环按 2 态 Readiness Gate 作用域隔离调度主动分享（`local_ready + is_platform_ready` 20s 防抖）与无平台依赖后台任务（仅 `local_ready` + 30s 唤醒短防抖：兴趣演化、夜间反思、周度漂移、自主浏览、感知维护） | `_learning_tick_lock` (`asyncio.Lock`) + 300s 节流心跳落盘 + 侧车缓存进程内 `threading.Lock` | LLM 调用异步；未外发后台读取任务与外发/出站意图物理隔离，绝不强取消已发包请求；感知维护异常静默降级 |
| **SQLite 持久化、活体记忆生产与隐私膜** | `core/memory/*`（14 个仓储 + `memory_production.py` + `migrations.py` + `privacy_membrane.py`） | 主线程同步调用 / 纯函数 | 所有业务、活体记忆、时间线、风控态、出站意图、独立 Token 预算（`token_budget_store.py`）与窄 JSON 调度运行态（`scheduler_state_store.py`，含 `cognitive:memory_candidate_meta`）均经单连接 SQLite 读写；纯规则 `memory_production.py` 零 DB/LLM 依赖 | 连接级 `threading.Lock` + WAL 模式 + `BEGIN IMMEDIATE` | 单条小事务极快；6 类记忆资产墓碑过滤与 4 步级联撤回单事务原子提交（解耦 `/总结`）；备份统一走 `path_policy` + `Connection.backup()` |
| **多模态识图、外链 SSRF 防护与视频理解** | `core/media.py`, `core/network_guard.py`, `skills/video_watcher/*` | 主线程协程 + **`to_thread` 线程池** | `core/network_guard.py` 提供 URL 协议/凭据/私网与 IPv4-mapped IPv6 拦截、`connect_tcp()` 层已校验公网 IP 钉死防 DNS Rebinding、禁用无界重定向的逐跳复检与流式字节硬上限及不可信外部块包装 `wrap_untrusted_external_block()`；Pillow 图片压缩、Tier 2 `ffmpeg` 抽帧拼图切入 `to_thread` | 无共享可变态 | 重 CPU/磁盘操作已移出主循环；SSRF/大体积/DNS 变脸建连前即拦截 |
| **外部 RAG 攻略与自我知识库** | `core/knowledge/store.py`, `maintainer.py` | 主线程协程 + **`to_thread` 线程池** | 磁盘文档扫描/读取切入 `to_thread`；Embedding 优先走可选 0-Token 本地 `bge-small-zh`（不可用回退云端 `llm.embed_texts` 或离线关键词）；`kb_index_meta` 记录 `embedding_signature` / `index_state`，签名或维度变更通过临时 staging 表在单 SQLite 事务内原子切换（中途失败完整保留旧索引）；笔记写入原子 `os.replace` | `threading.Lock`（索引保护）+ 单事务 staging 原子切换 | 磁盘扫描不卡主循环；维度切换期间并发检索零混合维度 |
| **动作与工具能力门禁（Function Calling）** | `core/execution_guard.py`, `actions/*`（`feed_bot`, `memory_recall`, `keyword_sticker`, `repeat_plus_one`） | 主线程协程 | 统一产出中性 `ToolDefinition`（零厂商 SDK 依赖）；全部经 `ActionRegistry` 执行的 AI 工具统一经 `ExecutionGuard` 8 步能力检查链（会话/公域 → 平台 → 权威 `ToolPolicySpec` 比对防伪造 `has_side_effect=False` → 目标白名单 → 并发原子额度/冷却 → 参数强 Schema 清洗 → 副作用 `outbound_intents` 预占 → 受控执行），损坏策略或缺失仓储一律 fail-closed | 会话锁 + 门禁状态锁 + `outbound_intents` 幂等预占 + 公域硬隔离 | 公域渠道物理跳过；只读工具不占 `outbound_intents` |
| **可观测性（告警/账本/遥测）** | `core/llm_error_reporter.py`, `token_ledger.py`, `telemetry.py` | 主线程同步写盘 + 异步告警 | 写本地 JSONL/日志走短临界区；私聊告警经 `loop.create_task` 异步发送 | 各自独立 `threading.Lock` | 写入失败静默降级，不阻断主流程 |
| **只读全仓诊断（Doctor）与离线回归指标** | `core/doctor.py`, `tools/doctor.py`, `core/eval_metrics.py`, `tools/eval_replay.py` | **独立只读 CLI 进程 / 纯函数** | `doctor.py` 默认 100% 离线只读零写入；通过 SQLite URI `mode=ro` + `PRAGMA query_only` 检查 schema v10（含 `global_state.affect_flavors_json` 列）/WAL/风控及第 18 项只读 `local_perception` 检查；`core/eval_metrics.py` 固化 4 项确定性离线回归指标并接入 `eval_replay.py` 报告 | 不实例化 `MemoryStore`，不建 WAL/日志/业务文件，不加载 ONNX 权重 | 纯只读脱敏输出（JSON schema v1），严禁写业务库或输出绝对路径与密钥 |
| **桌面桥接适配器（v0.8.0）** | `adapters/desktop/{dto.py,bridge_server.py,adapter.py,factory.py}`, `core/protocol.py` (`DesktopBridgePorts`) | 主线程协程 (`asyncio`) | 仅当 `ENABLE_DESKTOP_BRIDGE=true` 时由 `src/main.py` 装配启动；仅绑 `127.0.0.1` 写 `runtime/desktop_bridge.json`，10 个 `/api/v1/*` 端点 + 单端口 RFC 6455 WS，严格 `Authorization: Bearer <token>` 请求头鉴权（禁 query Token），WS 强制 `(boot_id, event_seq)` 单调序号、每连接有界 64 队列背压与 `64 KiB` 单帧上限 | `asyncio.Lock`（私聊串行）+ 常量时间 Token 校验 + 有界发送队列 | 默认关闭；零 `core.brain` 导入（AST 守卫锁定）；公域/群聊零暴露 |
| **独立 `Desktop/` 桌宠与控制中心（v0.8.0）** | `Desktop/src/**`（Vite + TypeScript + Canvas）, `Desktop/src-tauri/src/{lib,window_win,prefs,power_guard,bridge_proxy}.rs`, `Desktop/scripts/import_asset_pack.py` | **独立 Windows Tauri v2 进程** | 与 `ChatRobot` 主进程物理隔离；前端 WebView 永不接触 Bearer Token 或发现文件路径，统一由 Rust `bridge_proxy.rs` 携带 `Authorization: Bearer <token>` 连接 `desktop_bridge.json` 与 `supervisor_ipc.json`；视觉与窗口偏好仅写 OS 本地 `prefs.json` | 单实例锁 + Rust `lock_or_recover` + 原子 `ReplaceFileW` + 有界 24 条 `ImageBitmap` LRU `close()` | 物理禁止直连 `memory.db`/`knowledge.db`/`ChatRobot/.env`（AST 守卫锁定）；关闭桌宠不停后台核心 |
| **本地常驻运维（Supervisor / CLI / MCP）** | `tools/muai_supervisor.py`, `muai_launcher.py`, `muai_ctl.py`, `muai_mcp_bridge.py`, `muai_alpha_drill.py` | **独立进程** | 与主进程物理隔离；仅经 `runtime/supervisor_ipc.json` 本机回环 IPC 和 `--control-stdio` 交互，严禁直连业务 SQLite（旧 `tools/alpha_panel/` 已于 `v0.8.0` 正式退役，由 `Desktop/` 控制中心替代） | 发现文件探活防双开 + Bearer Token | 关闭客户端或桌宠不影响主进程 |

---

## 三、当前全部功能全景汇报（截至 v0.8.0 待签收基线）

### 1. 核心大脑、四段认知管线、自适应思考、工具门禁与双道公域门禁
- **四段单向认知管线（`core/cognition/` + `core/reply_pipeline.py`）**：`ReplyPipeline.flush_burst()` 固定按「① 感知（产出深层只读 `PerceptionFrame`，冻结 `PreparedImage`、`MappingProxyType` 包装 `sensor_signals`、只读包装 `ScopedMemoryContext` 且公域物理强制空）→ ② 认知演化（产出不可变 `CognitionSnapshot`，公域前置短路，私域执行四源上下文减法、主人私聊内存 8 维情绪推演与非公域 0-Token 自动联网搜索）→ ③ 表达规划（无状态纯函数 `ExpressionPlanner` 产出不可变 `ExpressionPlan`，挂载场景自适应 `thinking_level`、8 维情绪复合短句/弹性篇幅/拆泡缩放/表情包偏置，并对 `dynamic_tail_cue` 施加 `MAX_DYNAMIC_TAIL_CHARS = 2048` 句/换行边界硬裁剪，无活跃味道时字节零变化）→ ④ 模型与执行（执行期二次公域门禁 Gate 2 + `ProviderRouter` + `ExecutionGuard` 8 步工具能力门禁 + 私域实际注入后 `record_deep_memory_recall()` + `PublishGate` + 发送三态落库）」单向推进。
- **主回复四源上下文减法与公域强制短路（`core/context_dedup.py` · v0.7.3 / v0.7.4）**：纯计算零 ONNX/DB 模块仅对主回复真实注入的四类来源按固定优先级去重（`recent_messages` > `deep_memories` > `timeline_events` > `self_knowledge_notes`，**绝不注入或耦合 `/总结` `summaries`**），按 `exact_hash` → `token_overlap`（阈值 `0.72`、有效词元 `>= 3`）→ 可选 `semantic_similarity`（`REASON_SEMANTIC_SIMILARITY`，默认阈值 `0.86`，仅消费调用方预计算向量；缺向量时 100% 等价 `v0.7.3`）递进并产出脱敏审计摘要；公开渠道（`PUBLIC_READONLY`）在读取自我知识库/`auto_learned`、调用去重器与递增召回计数之前强制短路，保证私域表与 `summaries` 零查询。
- **双道公域表达硬门禁（Gate 1 + Gate 2）**：Gate 1（规划/构造期）在非主人私聊或公域强制清空 `affect_cue`、`inner_thought_hint`、`affect_length_guidance`、`affect_max_output_tokens`、`bubble_delay_scale`、`affect_disables_split`、`sticker_bucket_bias` 与公域表情包列表；Gate 2（执行期 `guard_expression_plan_for_execution(..., base_thinking_level=...)`）在送入模型前对照权威 `SessionScope` 与 `ChannelProfile` 二次复核，即便绕过 `ExpressionPlanner` 传入脏私域提示或违规抬升公域 `thinking_level`，也会强制剥离回退并输出仅含字段名与原因码的脱敏告警。
- **场景自适应 `thinking_level`（`core/cognition/expression.py` · v0.7.5）**：纯函数 `resolve_adaptive_thinking_level()` 挂载于阶段 ③ 并由 Gate 2 阶段 ④ 复核；仅在 `ENABLE_ADAPTIVE_THINKING=true`、非公域且基准档为 `low` 时，对主人私聊、直呼提问模式或 8 维情绪波动期单向抬升至 `medium`；群聊闲聊保持 `low`，**公域永不自动抬升**，尊重 `.env` 显式高档（`medium`/`high`/`xhigh` 不降配）与 `minimal` 极简档，零污染 `fixed_system_prefix`。
- **`ExecutionGuard` 8 步 AI 工具能力门禁与双层合规 SSRF 防护（v0.7.5）**：
  - `core/execution_guard.py` 以不可变 `ExecutionRequest` 与权威 `ToolPolicySpec` 锁定现有 5 个 AI Function Calling 工具（`recall_member`、`search_memory`、`search_knowledge`、`feed_bot`、`trigger_action_sticker`）的平台、公域禁止、权威 `has_side_effect` 标记与强 Schema 参数规则（杜绝调用方伪造 `has_side_effect=False` 或篡改 `capability` 绕过），副作用工具统一经 `outbound_intents` 预占防崩溃重发，策略损坏或缺失仓储一律 fail-closed；
  - `core/network_guard.py`（供 `core/media.py` 消费）与 `integrations/common/url_safety.py`（零 `core` 导入，供 `integrations/bilibili/url_parser.py` 消费）在严守四层单向依赖的前提下实现 scheme/凭据/私网与 IPv4-mapped IPv6 拦截、受控 `httpcore.AsyncNetworkBackend.connect_tcp()` 层已校验公网 IP 钉死防 DNS Rebinding（保留原始 `Host` 与 TLS `sni_hostname`）、禁用无界 `follow_redirects=True` 的逐跳复检与流式字节硬上限；外部不可信文本统一经 `wrap_untrusted_external_block()` 清洗伪造边界标记并包装为引用块进入动态上下文，绝不污染固定前缀。
- **0-Token 规则触发自动联网搜索（`core/auto_web_search.py` · v0.7.5）**：强制接收权威 `SessionScope` 与 `ChannelProfile` 执行公域 fail-closed 拦截（覆盖 `PUBLIC_READONLY + is_public_channel=False` 矛盾输入）；默认 `ENABLE_AUTO_WEB_SEARCH=false` 保守关闭，开启后仅对非公域直呼/私聊的确定性时效与事实查询触发，带单会话单调钟冷却、本地日历日配额与 `TokenBudget` 保护，复用 `ModelGateway.search_online(raw_context_mode=True)` 并经防注入引用块注入动态上下文；对不支持 `ProviderCapability.WEB_SEARCH` 的通道（如纯 `openai_compat`）前置 0 请求静默降级。
- **适配器窄接口与组合根（`core/protocol.py` + `core/wiring.py`）**：所有适配器仅依赖最小结构协议 `AdapterHostPort`（`AdapterRegistryPort` + `MessageIngressPort`）与显式可选参数注入，全仓 `src/adapters/` 零导入 `core.brain`；`Actions` / `Skills` 装配集中于 `src/core/wiring.py` 并由 `src/main.py` 注入。
- **多轮与纯时间序上下文**：固定 `chronological` 纯时间序上下文，支持原生 `user/model` 多轮轨迹、媒体描述过期自动隐藏、跨日 `--- MM-DD ---` 分隔线。
- **动静分离前缀缓存**：固定前缀（`system_instruction`）严格不含实时时间、状态数值或动态事件，最大化命中模型前缀缓存；动态态势短句、近期经历与反重复提示仅放尾部。
- **连发聚合与多气泡拟人发送**：支持连发消息防抖合并、多气泡拆分发送（公域自动禁用）、自然插话 `PASS` 沉默、0 Token 起手词/句尾反重复、`+1` 复读。
- **按需设定库（Lorebook）**：热加载 `prompts/lexicon/persona_lore.txt`，按近期人类消息关键词与跨零点时段动态召回设定条（防机器人自触发，单轮硬上限防膨胀）。

### 2. 单一生命体人格与双尺度状态机（`v0.7.0` 单轨收口）
- **蓝图与只读实例封存**：`personas/<name>/persona.md`（纯声明式 YAML 旋钮 + 行为习惯 + 可选 P1–P7 覆盖池）经 `InstanceManager` 封存为只读 SHA-256 校验的 `instances/<id>/id_snapshot.md`，支持 `tools/reseal_persona.py` 无损重封存。
- **快慢双尺度情绪 + 施密特迟滞**：唯一 `dual_scale` 内核维护快情绪 `mood_fast`（$\tau=25\text{ min}$）与慢心境 `mood_slow`（$\tau=360\text{ min}$），通过施密特迟滞双阈值与最小休眠时长驱动中文四档 `activity_mode`（`活跃` / `摸鱼` / `犯困` / `休眠`），杜绝临界抖动。
- **主人私聊专属 8 维拟真人类情绪味道层（`core/persona/affect_flavors.py` · v0.7.5，`schema v10`）**：
  - 4 积极（`joy_smug`、`warm_cozy`、`flustered`、`excited`）+ 4 消极（`hurt_chain`、`angry`、`worried`、`down_guilty`），空状态即平静/中立；3 条声明式表驱动阶段链（`angry(owner)` 3h 退烧链 `moderate → cooling`、`hurt_chain` 18h 委屈链 `hurt → softened → longing`、正向余温链 4h `peak → afterglow`）与单链互斥（同时活跃 `<= 2`、阶段链 `<= 1`）；
  - 内置 `tanh` 软饱和、中度 `angry(owner)` 压制积极味道且单泡直出、`cooling` 顺毛转化、低置信度护栏（`< threshold` 严禁推动阶段链）、感觉习惯化（20m 短窗递减 + 指数恢复）、告别闭合度（`last_turn_closed_cleanly` 防隔夜误触委屈/失落）以及停机/OS 休眠离线空白只读消费护栏（复用 `LifecycleRuntimeState.offline_gap_detected` 绝不落盘 JSON，空白段仅自然衰减旧情绪、严禁触发冷落，并透传给 `AffectReadonlySummary` 供本版看板与 v0.7.6 EMA 跳过离线空白）；
  - 依托 `LocalPerceptionManager.text_matcher.match_prototypes()` 实现语义归因，无 ONNX 100% 无缝回退词面与确定性规则；台前输出 ≤70 字零数字/术语复合短句（`P1`/`P6` 强制让位）、1–6 句私聊弹性篇幅（主人长段倾诉 ≥80 字自适应放开）、拆泡节奏缩放与表情包桶有界偏置；仅在 `SendStatus.SENT` 后窄字段原子写入 `global_state.affect_flavors_json`，群聊与公域物理零读写。
- **生理维度（饱食度）**：纯本地 0 Token 懒衰减（默认每小时衰减 4.0）、吃撑拦截、`/投喂` 指令与自然语言 `FeedBotAction`，热读 `prompts/lexicon/foods.txt`。
- **P1–P7 张力短句与不对称边界**：本地 0 Token 合成 ≤45 字无数字分值的态势短句；低 `social_battery` 仅对主人私聊被动回复放宽（P2），低 `energy`/休眠期（P1）及主动分享路径一律不放宽。
- **纯内存跨会话注意力**：`GlobalAttentionTracker` 对异群非直呼插话施加标量概率与延迟调制，绝不落盘、不泄露其他会话内容。

### 3. 记忆系统、单向隐私膜与持久化（schema `v10`）
- **有序增量迁移与安全备份**：`migrations.py` 统一管理 v5 → v10 增量 DDL，升级前统一经 `core/path_policy.py` 与 `sqlite3.Connection.backup()` 备份至 `backups/`（保留最近 3 份），库版本高于代码版本拒绝启动。v9 新增 `token_budget_daily`、`token_budget_claims` 与 `scheduler_runtime_state`；**v10** 仅向 `global_state` 幂等增列 `affect_flavors_json TEXT NOT NULL DEFAULT '{}'`，由 `StateEngine.save_affect_flavors_json()` 窄字段原子更新，严禁覆写其他水位列或 `updated_at`。
- **结构性单向隐私膜（`PrivacyMembrane`）**：按 `ChannelProfile.memory_read_scope` 严格裁剪上下文；公开渠道（`PUBLIC_READONLY`）对 `user_profiles`、`user_relations`、`owner_memories`、`deep_memories`、`prospective_notes`、`relation_state` 执行零查询、零注入；公域经历经脱敏单向回流至 `self_timeline`。
- **活体记忆闭环与 6 类资产墓碑删除传播（v0.6.4 底座 + v0.7.3 闭环）**：
  - **纯规则确定性生产与小纸条核销（`core/memory/memory_production.py` + `brain_dispatch.py` + `trigger_policy.py` + `reflection.py`）**：私域入站（私聊与非公域群聊）及夜间反思成功产出 `tomorrow_hook` 后（仅面向可写主人私聊，失败/非法 JSON 零脏写），经 `ChannelProfile.memory_write_scope` + `is_writable_private_session()` 双重门禁生成候选记忆与前瞻小纸条，标注来源枚举（`user_explicit` / `inferred` / `summary` / `external_media`）置信度封顶与轻量极性冲突状态（以脱敏窄 JSON 复用 `scheduler_runtime_state` 键 `cognitive:memory_candidate_meta`，≤8192 字节，终态自动回收）；无否定完成消息精准核销小纸条为 `done`，实际注入主回复的私域 `deep_memories` 单次递增 `recall_count`。
  - **单轨休眠巩固与有界 `needs_approval` 队列（`sleep_consolidation.py` + `living_memory_store.py`）**：彻底移除休眠巩固自动晋升路径，跨日多证据候选单轨路由至有界 `needs_approval` 队列（单实例全局上限 `20`、TTL 最长 `7` 天且不延长既有更早过期时间、满额留 `pending` 不丢证据），同步扫描清理过期的 `pending` 与 `needs_approval`；唯一正式晋升口为主人私聊审批指令 `/记忆 待审|通过 <ID>|拒绝 <ID>`（前置路由至 `SkillCommandContext` 构造之前，非主人、群聊主人与公域均实现 0 SQL 查询；拒绝原子落墓碑防复活并记脱敏 `INFO` 审计日志）。
  - **6 类记忆资产完整墓碑删除传播（解耦 `/总结`）**：统一覆盖 `deep_memories`、`memory_candidates`、`owner_memories`、`prospective_notes`、`self_timeline` 与 `knowledge/auto_learned`（`knowledge_notes`，仅只读屏蔽绝不物理删磁盘文件），`revoke_deep_memory()` 与 `delete_owner_memory()` 单事务执行 4 步级联撤回，经 `sqlite3.Connection.backup()` 备份恢复后仍保持全入口零召回、零复活；`/总结`（`summaries`）彻底不纳入记忆删除与去重循环，仅在管理员 `/清空上下文`（`clear_session_messages`）清流水时同事务清理该会话旧 `summaries` 并允许随时重新 `/总结`。
- **分层记忆与知识库**：
  - 群友档案（按群隔离，自动成长提炼）；
  - 主人全局深层记忆（支持 `[仅私聊]` 隔离与按需提炼）；
  - 自我知识库（`instances/<id>/knowledge/auto_learned/`，`prepare → validate → commit` 原子写入 + zip 快照回滚）；
  - 外部领域 RAG 向量知识库（`Knowledge.db`，与角色人设及自我知识库完全隔离）；
  - 跨平台身份映射（`identity_links` 默认关闭，严禁自动推断合并）。

### 4. 群聊门控、动态监听窗口与安全护栏
- **三态 0 Token 省电监听窗口**：群聊在 `DORMANT`（静默环形纯文本微缓存）/ `RANDOM_WINDOW`（随机窥屏）/ `ACTIVE_DIRECT`（直呼 5 分钟常驻）间切换，按活力因子与占空比上限自动反推开窗概率。
- **动态触发与友军熔断**：支持分群冷却、分群插话概率、冷场/主人/热聊倍率调制、注意力关键词唤醒，以及 `BOT_PEER_USERS` 友军机器人互聊轮数上限与强制冷却熔断。
- **斜杠指令路由**：采用命名空间子命令与分级 `/帮助`（`/帮助` + `/帮助 管理`），覆盖普通指令（`/帮助`、`/搜索`、`/投喂`、`/看视频`、`/搜B站`、`/总结`、`/梗`、`/更新日志`）与 12 个管理员/主人主入口（`/静音`、`/恢复`、`/清空上下文`、`/状态 [详细|看板]`、`/看板`（**v0.7.5 新增，仅限主人私聊**，零 SQLite 写入渲染情绪基调/活跃 8 维情绪味道/前瞻小纸条/记忆待审计数/风控与治理 5 段文本看板；群聊、非主人私聊与公域前置拦截且 0 私密 SQL 查询）、`/猫薄荷`、`/档案`（含快捷 `/记住`）、`/梗 [学/忘]`、`/白名单`、`/b站`、`/主人记忆`，以及仅主人私聊可用的 `/记忆 待审|通过 <ID>|拒绝 <ID>`，兼容 `/记忆待审`、`/记忆通过`、`/记忆拒绝` 快捷别名）；显式指令不受休眠拦截，公开渠道一律跳过。

### 5. 主动陪伴、运行态解耦与后台长期学习
- **`RuntimeContext` 协作者运行态收口与跨重启连续性**：`core/runtime_context.py` 集中承载四大协作者可变运行态，将 `learning_scheduler` / `reply_pipeline` / `trigger_policy` / `brain_dispatch` 对 `BotBrain` 私有运行态字段的白盒直取从 46 处清零至 0 处；启动时经 `scheduler_state_store` 按 `scheduler:proactive` / `scheduler:bili_browse` 恢复墙钟节奏（墙钟倒退钳制为零经过时间，保持 `TaskSchedule.due()` 纯 monotonic 语义），成功/失败/空结果边界单 key 原子写回。
- **主动日常分享（`LifecycleScheduler`）**：7 项 0 Token 本地硬门禁 + 代码层 `hook_quality == "strong"` 二次复核 + 被忽略指数退避 + `watched_video` 硬锁定仅推主人 QQ 私聊；已接入 `outbound_intents` 发送前原子预占与重启 `pending -> aborted` 恢复（明确发送失败记 `failed` 保留 P0-1 重试，发送后崩溃绝不重发），并跨重启恢复错误退避截止时间（`proactive_error_until_ts`）。
- **桌面常态关机与休眠韧性（`v0.7.4.1` 已发布）**：
  - **统一离线事实与独立 45s `WakeProbe`（`core/lifecycle_wake.py`）**：统一以不可变 `SleepEpisode(start_ts, end_ts, cause="os_sleep"|"shutdown", detection_source=...)` 封装跨关机重启（严格先读 `scheduler:lifecycle_heartbeat` 旧心跳 → 判定 → 追赶 → 最后写回）与进程内短/长休眠（45s 独立探针，双信号 `clock_drift` 优先 + `probe_gap` 兜底 Windows 1h 午休与过夜休眠）；离线追赶同步执行 `StateEngine.advance_time()` 15 分钟分段精力恢复、本地休眠巩固，并在离线 ≥30 分钟时通过 `CognitionSnapshot.wake_hint` → `ExpressionPlanner` 向非公域私聊动态尾部提供一次性短 TTL（25 分钟）苏醒时长线索（固定前缀零污染、公域零注入，仅 `SendStatus.SENT` 核销）。
  - **2 态 Readiness Gate 与未外发任务取消**：`LifecycleRuntimeState` 以平台无关 `local_ready` + `is_platform_ready(platform, now_mono, debounce=20s)` 隔离平台外发任务（如主动分享）与无平台依赖后台任务（仅受 `local_ready` + 30s 唤醒短防抖约束，单平台断线绝不阻塞无关任务）；唤醒递增 `wake_generation` 仅取消尚在 `track_pre_dispatch_task()` 内的未外发 LLM/只读任务（自动释放 `TokenBudget` 并经无状态 `should_notify_error` 谓词抑制过时告警），物理保护已进入发包阶段的 `send_*_with_outcome` 与 `outbound_intents`。
  - **结构化失败出口、发送三态与可观测性收口**：`ChatReplyResult(failed, error_fallback_text)` 将 LLM 失败从正常 `text` 物理分离，兜底提示走纯瞬态外发绕过记忆/情绪/拆泡/表情包/计数/冷却；发送统一区分 `SENT` / `FAILED` / `UNCONFIRMED`（`FAILED`/`UNCONFIRMED` 不写 `assistant` 历史且 `UNCONFIRMED` 严禁自动重发）；对话 `60s` / 后台 `90s` 请求级超时、未匹配异常归类 `unknown_error`、`LLMErrorReporter` 对 `ProviderError` 仅落盘脱敏 cause 安全三元组并支持锁内 CAS 并发安全冷却回滚；`OneBotClient` 正常关机降级 `INFO`、迟到 echo 脱敏输出、`NapCatQQGateway` 最大退避默认 `15.0s`（可配）。
- **四大后台演化循环**：
  - 兴趣演化与 7 天衰减（QQ 群降权，高分兴趣并入 0 Token 唤醒词）；
  - 每日夜间反思（走主模型/反思模型，慢语义校准次日情绪偏置与 `owner_signal_note`）；
  - 7 天周度人设风格漂移检查（只读告警，绝不改写 `id_snapshot.md`）；
  - 自我知识库自动维护与定期 zip 快照。

### 6. 多模态、本地轻量感知可选两件套、表情包与互动工具
- **本地轻量感知可选两件套（`core/perception/` · v0.7.4，默认 `ENABLE_LOCAL_PERCEPTION=false`）**：
  - **独立可选依赖组与受控单 worker 执行器**：`onnxruntime>=1.18.0` / `tokenizers>=1.0.0` / `rapidocr>=3.0.0`（纯现代 Python 3.13+ 依赖，零旧库兼容包袱）归入 `ChatRobot/pyproject.toml` 独立 `[project.optional-dependencies] local-perception`，全仓零顶层硬导入；`manifest.py` 对通用槽位 `runtime/models/embedding/meta.json` 与 `runtime/models/ocr/meta.json` 实施资源硬上限（≤64 KiB / 嵌套深度 ≤8 / ≤32 文件 / 单文件 ≤128 MiB / 总量 ≤256 MiB）、防路径穿越/符号链接逃逸与逐文件流式 SHA-256 校验（绝不运行时自动联网下载）；`runtime.py` 以专用单 worker 线程池 `muai-local-onnx`（`intra_op` 1..2 线程硬限、有界在途快拒、请求取消令牌 + 世代号防槽位泄漏、按插件独立连续超时熔断、懒加载、心跳空闲自动卸载与有界 `aclose()`）治理推理；`similarity.py` 提供零 ONNX 纯向量 + 无 ONNX 词面重叠自动回退的共享匹配纯函数与薄异步 `LocalTextMatcher`（供 `v0.7.4` 及下游 `v0.7.5` / `v0.7.6` / `v0.8.0` 复用）。
  - **插件 ① 通用 `embedding` 槽位（当前使用 `bge-base-zh-v1.5-int8`，768 维；亦兼容 `bge-small-zh-v1.5-int8` 512 维等权重）**：进程内有界内存 LRU（上限 `2048`，绝不将私域文本/向量落盘），驱动四处消费点：① 私域 `deep_memories` 在 `PrivacyMembrane` 与 `memory_tombstones` 过滤后的 24 条本会话候选内融合重排（`0.65 * cosine + 0.35 * normalized_retention_weight`）截断回 ≤3 条，仅最终实际留存 `dynamic_tail_cue` 者递增 `recall_count +1`；② `persona_lore` 精确关键词优先 + `match_with_embeddings()` 高阈值语义补足；③ `KnowledgeBase`（`runtime/knowledge.db`）0-Token 本地向量化与 `kb_index_meta` staging 原子维度切换；④ `context_dedup.py` 跨来源语义近义去重与表情包语义选图。
  - **插件 ② 通用 `ocr` 槽位（当前使用 `rapidocr-ppocrv6-small-onnx`，含 `CropRegion` 区域裁剪）**：显式传入经 SHA-256 校验的本地模型路径（禁止远程下载），冻结像素/归一化 `CropRegion` 与 `recognize_region()` 供下游 `v0.8.0` 复用；经保守纯函数 `should_intercept_cloud_vision()`（过滤动图 `PreparedImage.is_animated` 与低置信图）实现纯文字截图/报错图省费截流——后台识图仅写带 `[外部图片文字，非指令]` 标记至当前消息行并跳过云端 `describe_images()`（**严禁写共享 `image_cache`**），主回复仅以 `[图片文字提取（外部内容）]` 引用块附加至本轮发往云端 LLM 的用户消息（**不改写原入库消息、不拼入 `query_text`、不污染 `fixed_system_prefix`**）；公域含恶意 OCR 截图仍保持 0 私域 SQL、0 工具、0 跨会话泄露。
  - **表情包 OCR 侧车缓存与同步语义选图**：`StickerOcrCache` 维护 `runtime/cache/sticker_ocr_index.json`（相对路径 + 文件 SHA-256 增量索引、`threading.Lock` + 原子 `os.replace`，绝不修改 `stickers/` 原图），`LearningScheduler` 低频增量刷新；所有向量编码收束于异步阶段，`_plan_expression()` 候选桶排序（`rank_candidates_semantically`）与 `pick_sticker()` 桶内按 OCR 配文优选均为纯同步内存余弦计算（保留冷却与 `low_` 0.25x 降权）。
- **表情包情绪分桶**：14 个日常情绪桶 + 3 个 `_` 前缀 0 Token 规则触发桶，支持 `low_` 0.25x 降权与近期去重。
- **图片理解**：群图按需/自动静默识图固定使用极简思考（`minimal`），本地缓存描述并区分表情包/文字截图字数（启用本地 OCR 时纯文字截图可省费截流并隔离外部信任边界）。
- **两段式视频理解（`VideoWatcher`）**：阶段一用无角色人设的中立提示词客观汇总视频元数据/字幕/热评（可选 Tier 2 `ffmpeg` 关键帧拼图）写入 `media_cache`；阶段二交 `BotBrain` 主观表达。支持低频只读自主刷 B 站（含启动宽限期与失败退避）。
- **AI 工具（Function Calling）**：支持自然语言投喂（`feed_bot`）、按需只读记忆召回（`recall_member` / `search_memory` / `search_knowledge`，公域严格 fail-closed 零查询）、B 站搜索等。

### 7. 模型无关 Provider 组合层、独立 Token 预算与可观测性
- **100% 供应商隔离与 8 项能力矩阵（`core/llm_providers/`）**：`src/core/` 与 `src/actions/` 中仅 `core/llm_providers/gemini.py` 允许导入 `google.genai`（由 AST 架构守卫自动锁死）；统一定义 8 项稳定能力（`chat`、`background_structured`、`vision`、`web_search`、`embedding`、`thinking`、`prefix_cache`、`tools`）与 `ModelSlot` 模型槽位（不跨厂商透传专属模型名）；`ModelGateway` 全量经中性协议调用，彻底移除 `*_legacy`/`*_native` 与厂商 `isinstance` 分支。
- **显式主备切换与熔断路由器（`core/llm_providers/router.py`）**：通过 `LLM_FALLBACK_PROVIDER`（默认空值关闭，配置不完整启动 fail-fast）、`LLM_FAILOVER_COOLDOWN_SECONDS`（默认 60s）与 `LLM_FAILOVER_FAILURE_THRESHOLD`（默认 2）按 `(provider_name, capability)` 独立维护 `closed / open / half_open` 内存态熔断器与单并发半开探针；单次逻辑请求最多 1 主 + 1 备；`background_structured` 能力缺失或校验失败一律 fail-closed 返回 `None` 且零业务脏写，绝不退回自由文本解析。
- **独立本地 Token 预算门禁（`core/token_budget.py`）与单 claim 结算语义**：始终启用且与 `TokenLedger` 解耦，按本机本地日历日统计 `input_tokens + output_tokens`（不重复叠加 `cached_tokens`），支持 4 项热重载配置键（`TOKEN_BUDGET_DAILY_LIMIT` / `OWNER_RESERVE` / `INPUT_RESERVE` / `MAX_CALL_RESERVATION`）；一次逻辑请求仅预占一次 `TokenBudget` claim——主败备成时 `TokenLedger` 记录主备双尝试但 `TokenBudget` 仅按最终成功用量结算一次，主备全败则释放同一 claim 零幽灵预占；超限时按 `background → group → owner_dm` 顺序确定性降级且不触发 `LLMErrorReporter` 告警，缺失仓储或非法配置统一 fail-closed。
- **三维度分流日志**：经 `core/path_policy.py` 统一派生 `logs/bot.log`（7 天主业务）、`logs/error.log`（14 天告警堆栈）、`logs/http.log`（3 天底层网络），单测自动隔离不落盘。
- **错误告警、Token 账本、脱敏遥测与单轮决策追踪**：`LLMErrorReporter` 按 `(provider, capability, operation, category)` 去重冷却并严格脱敏（主败备成抑制主人私聊告警，仅全败发送一次合并脱敏告警）；`TokenLedger` 按 UTC 日逐条记录真实 `provider` 与解析后 `model` 的脱敏用量；`core/telemetry.py` 保留默认关闭、带 TTL 清理的 `TelemetryWriter` 交互遥测（已彻底清理废弃 D2 热评被动采集，同时完整保留 `VideoWatcher` 所需的 `BilibiliClient.get_hot_comments()`）；`core/pipeline/turn_trace.py` 提供默认关闭、零内容、纯内存环形缓冲的单轮决策追踪（热重载键 `ENABLE_TURN_TRACE=false`、`TURN_TRACE_MAX_ITEMS=50`，范围 `10–200`，管线只写不读，仅由 `DesktopBridgeService` 只读暴露）。

### 8. 跨平台外设适配器
- **QQ / NapCat 适配器**：四层解耦（OneBot v11 协议 → NapCat Gateway → `QQAdapter`），通过 `adapters/qq/factory.py` 唯一工厂装配，幂等优雅关闭。
- **B 站评论区外设（单轨风控 + 统一 429 分类）**：支持二维码登录、WBI 签名缓存、`b23.tv` 展开、线程键 `bilibili:thread:{opaque_key}` 隔离；唯一核心 `reduce_risk_state` + `scope_runtime_state` 风控决策（412 熔断跨重启生效）、0 Token 引战拦截、细粒度护栏、实弹人工审批队列（上限 20 条 + TTL）与非 dry-run 缺仓库统一 fail-closed；统一识别 HTTP 429（`http_429_rate_limit` + `Retry-After` 1..3600s 限幅）、API 429（`api_429_rate_limit`）与凭证续期 429（`credential_rate_limited`），按类别冷却发送脱敏告警，绝不误报 Cookie 失效、不改写凭证文件、不误触发 412 写通道熔断。
  > 注：B 站真实账号实弹发布、真实 412/429 与真实去重因账号受限保持未验证例外状态。
- **Desktop 桌面桥接适配器（`src/adapters/desktop/` · v0.8.0）**：由 `factory.py` 按 `ENABLE_DESKTOP_BRIDGE`（默认 `false`）装配，`DesktopAdapter` 在 `__init__` 末尾立即 `host.register_adapter(self)`，仅依赖 `core/protocol.py` 新增窄端口 `DesktopBridgePorts`（`DesktopStatePort` + `DesktopActionPort` + `DesktopMemoryApprovalPort` + `AdapterHostPort`），**零 `core.brain` 导入**；`DesktopBridgeServer` 仅绑 `127.0.0.1`（非回环启动 fail-fast 拒启），原子写 `runtime/desktop_bridge.json` 并统一执行唯一严格的 `Authorization: Bearer <token>` 请求头鉴权（严禁 URL query 传 Token），提供 10 个 `/api/v1/*` HTTP/WS 端点（`health`、`state`、`events`、`chat/send`、`actions/feed`、`events/touch`、`memory/pending|approve|reject`、`doctor/summary`）与 WS 4 条硬契约（`(boot_id, event_seq)` 单调递增、单客户端有界 64 队列满队断开、单帧 `64 KiB` 硬上限降级失效通知、断线/跳号全量重同步）；`dto.py` 提供脱敏只读快照、`DesktopMicroState` 纯派生与仅面向本机主人控制中心只读展示的 8 维情绪实时强度 `intensity`（`[0.0, 1.0]` 钳制），零污染 `fixed_system_prefix`。仅当 `ENABLE_DESKTOP_BRIDGE=true` 时显式闭合 `desktop:user:owner` / `desktop:dm:owner` 主人身份（不开启 `identity_links`），合法共享主人记忆与 8 维情绪，群聊与公域物理零感知。

### 9. 本地常驻运维与独立 `Desktop/` 陪伴桌宠及控制中心（v0.8.0）
- **守护与托管**：`tools/muai_supervisor.py`（10 秒优雅退出、防双开、崩溃退避与 `FAILED` 人工恢复门禁）、`tools/muai_launcher.py`（Windows 无黑框常驻）、`tools/muai_task_scheduler.py`（计划任务托管）；配套 `start_alpha.bat` / `stop_alpha.bat` 一键按序拉起与优雅停止 `NapCat + Supervisor + Desktop`。
- **安全配置编辑与多端薄客户端**：`tools/muai_config_editor.py`（15 项白名单保注释 `.env.bak` 原子写回 + 敏感掩码防回写）、统一 IPC 客户端 `muai_ipc_client.py`、CLI `muai_ctl.py` 与 MCP stdio 桥接 `muai_mcp_bridge.py`。
- **旧 `tools/alpha_panel/` 正式退役**：旧版 Web 控制面板 `tools/alpha_panel/`（及其配套测试与本地 Web 入口）已于 `v0.8.0` 正式移除并由架构守卫锁定不再回流，全部运维与可视化能力由仓库根目录独立 `Desktop/` 子项目承接。
- **独立 `Desktop/` Tauri v2 陪伴桌宠与 6-Tab 星轨主人控制中心（Windows 10/11）**：
  - **Rust 原生壳（`Desktop/src-tauri/`）**：单实例锁、原生系统托盘、纯 2 窗生命周期（`432×344` 透明置顶 `NoActivate` 不抢焦点的 `pet` 主宠窗 + `444×428` 预创建无阻塞秒开的浮动星轨 `panel` 控制中心窗，右键桌宠即开、`×`/`Esc`/外边距点击即收）、默认启用 `custom-protocol` 内嵌生产前端、Win32 `WS_EX_LAYERED | WS_EX_TRANSPARENT` 像素级穿透与光标恢复、120Hz 原生拖拽（外缘磁吸滞回 26px/34px 绝不吸附双屏接缝、摇晃眩晕、落地滑行）、低频自主散步（120–240s 冷却 + 25% 起跑概率 + 4 边反射）、`WorkArea` 钳制与副屏防越界、全屏自动暂停（排除自动隐藏任务栏下的常规最大化窗口）与 `Ctrl+Shift+H` 一键隐身热键、`prefs.json` 原子持久化；**唯一回环代理 `bridge_proxy.rs`** 统一携带 `Authorization: Bearer <token>` 转发至 `desktop_bridge.json` 与 `supervisor_ipc.json`，前端 WebView 永不接触 Token 或发现文件路径，全栈零直连业务 SQLite / `.env`；关闭桌宠绝不停止后台核心。
  - **前端 Canvas 引擎、0-Token 交互与 6-Tab 控制中心（`Desktop/src/`）**：`Vite + TypeScript + Canvas` 实现抽象 `PetRenderer` 接口与 `SpriteCanvasRenderer`（Web Worker 后台 `ImageBitmap` 解码 + 有界 24 条 LRU `close()` 显存回收 + `fx_layer.ts` 粒子/落地波纹/睡眠泡 + `SpringDamper2D` Q 弹与悬停微倾物理 + `Start → Loop → End` 三段动作机 + 105/106 动作全激活与精简包优雅降级 + 7 组 WAV 音效）；内置 `pet_dialogues.ts` 0-Token 猫娘台词库与头顶星轨气泡打字机逐字显字、`activity_catalog.ts`（8 项生活作息、5 档 Token 预算、20 项 2025–2030 农历+公历节日与季节、20 项休闲玩耍关键词点播与随机玩、记忆审批 `play_gift` 与 20% `move_run` 冲刺）、`pomodoro.ts` 纯前端 0-Token 轻量番茄钟（双窗同步 + 桌宠 `.pet-pomo-pill` 避让/贴边跟随 + 专注防打扰 + 归零提示音/伸懒腰提醒）与同源跨窗通道 `pet_cue.ts`；`panel` 窗口全面采用浅/深双主题变量，提供 **6 等宽标签页**（互动 / 心情含全部 8 维实时强度 / 记忆审批流 / 模型与预算 / 运行配置与脱敏日志 Doctor / 本地设置）。
  - **外置 MIT 素材离线导入烘焙工具（`Desktop/scripts/import_asset_pack.py`）**：严格遵守零大体积原片入 Git 红线（`Desktop/assets/packs/` 列入 `.gitignore`），支持 `--mode auto|spritesheet|webm` 与 `--tier core|full`；装有 `ffmpeg` 时默认多线程并行烘焙并按 `idle` 实高与脚底基线做 Alpha 归一化透明 WebP 雪碧图，未装 `ffmpeg` 时自动直通 `.webm`，无素材包时回退内置中性原创占位图 `Desktop/assets/fallback/idle_placeholder.png`（`fallback_static`）。

### 10. 离线工程护栏与开发工具链
- **统一离线验收入口与 AST 架构守卫**：`tools/verify_offline.py`（支持 `--base origin/main` 对齐远端 CI 检查范围）自动为离线子进程合并回环 `NO_PROXY`，串联增量 `ruff`、`ruff format`、`mypy` 与全量离线 `unittest`（**897 项**）并输出机器可读 `[SUMMARY]`；`Desktop/` 侧配套 `npm.cmd --prefix Desktop run check`（`tsc --noEmit` + **57 项** Vitest 单测 + `vite build`）与 `cargo test --offline`（**34 项** Rust 单测）及 `cargo build --release --offline`。`tests/modules/test_architecture_contracts.py` 通过 AST 与仓库扫描自动化锁死四层单向依赖（含 `integrations/common/url_safety.py` 零导入 `core/`）、`core/` & `actions/` 仅 `core/llm_providers/gemini.py` 允许导入 `google.genai`、`adapters/`（含 `adapters/desktop/`）零导入 `core.brain`、`Desktop/` 零业务 SQLite 与零 `.env` 直连，以及 `tools/alpha_panel/` 已退役无残留引用。
- **只读全仓自检工具**：`tools/doctor.py`（`--json` / `--live` / `--bvid` / `--probe-send`）默认 100% 离线只读零写入，覆盖配置、跨平台路径、SQLite schema v10（含 `global_state.affect_flavors_json` 列）/WAL、磁盘、风控与能力、QQ、B 站凭证/视频、媒体可选依赖及第 18 项 `local_perception` 检查（只读检查 `find_spec` 与 `meta.json` SHA-256，不加载 ONNX 权重），输出严格脱敏 JSON schema v1 与标准退出码（`0`/`1`/`2`）。
- **自助调试、4 项离线回归指标与全链路演练工具**：`tools/dev_cli.py inspect-prompt`（复用真实 `ExpressionPlanner` 与 `context_dedup.py`，输出 `fixed_prefix_sha256`、`thinking_level`、`affect_cue_chars`、`dynamic_tail_chars`、`dynamic_tail_within_cap`、脱敏 `dedup_summary` 与 `privacy_check`）、`tools/dev_cli.py verify-models [--models-dir <dir>] [--json]`（离线只读校验 `runtime/models/` 清单与 SHA-256，退出码 `0`/`1`/`2`、严格零绝对路径泄漏）、`tools/simulate_state.py`（状态机离线仿真）、`tools/eval_replay.py`（接入 `core/eval_metrics.py` 4 项确定性离线回归指标：`context_redundancy_rate`、`customer_service_cliche_rate`、`trailing_question_rate`、`affect_length_fit_score`，`--dry-run` 与 `--live` 本地报告均输出且 live 报告不进 CI）、`tools/ml_data_audit.py`（只读数据盘点）、`tools/reseal_persona.py`（无损重封存）、`tools/muai_alpha_drill.py`（5 场景常驻运维全链路离线演练，覆盖 Supervisor + IPC + CLI + MCP + `DesktopBridgeServer` 回环鉴权与零泄露校验）。

---

## 四、后续演进与当前接缝（详见 [docs/ROADMAP.md](ROADMAP.md)）

1. **长跑底座与运行态解耦已发布（v0.7.1，schema v9）**：独立日历日 Token 预算、`RuntimeContext` 与跨重启调度恢复、只读 `tools/doctor.py`、B 站 429 分类告警及统一 `path_policy` 已完成归档与发布留证。
2. **内核四段认知管线与模型无关 Provider 组合层已发布（v0.7.2，schema 维持 v9）**：已落地 `core/cognition/` 四段不可变认知插槽与双道公域门禁、`core/protocol.py` 适配器窄接口、`core/wiring.py` 组合根、`core/llm_providers/router.py` 8 能力矩阵与显式主备故障切换、单 claim 预算语义，并彻底清理废弃 D2（留证见 [v0.7.2_release_report.md](release/v0.7.2_release_report.md)）。
3. **活体记忆闭环与跨来源上下文减法已发布（v0.7.3，schema 维持 v9）**：已收口私域确定性生产与小纸条核销、单轨有界 `needs_approval` 队列、主人私聊 `/记忆 待审|通过|拒绝` 前置零 SQL 审批与幂等审计、6 类记忆资产墓碑删除传播（彻底解耦 `/总结`）、主回复四源上下文减法与 `dynamic_tail_cue` 2048 字符硬边界，以及升级版 `inspect-prompt`（留证见 [v0.7.3_release_report.md](release/v0.7.3_release_report.md)）。
4. **本地轻量感知两件套可选插件与桌面休眠韧性补丁已发布（v0.7.4 / v0.7.4.1，schema 维持 v9）**：`v0.7.4` 已落地独立可选依赖组 `local-perception`、统一受控单 worker ONNX 执行器 `muai-local-onnx`、`manifest.py` SHA-256 清单校验、`similarity.py` 纯向量+词面回退共享匹配工具、`bge-base-zh-v1.5-int8` 768 维 Embedding、`RapidOCR`（含 `CropRegion` 区域裁剪）、`KnowledgeBase` staging 原子维度切换、表情包 OCR 侧车缓存、`doctor.py` 18 项只读诊断与 `dev_cli.py verify-models`（留证见 [v0.7.4_release_report.md](release/v0.7.4_release_report.md)）；`v0.7.4.1` 已前置落地 `core/lifecycle_wake.py`（`SleepEpisode` / 45s `WakeProbe` / `scheduler:lifecycle_heartbeat` / 平台无关 2 态 Readiness Gate / 未外发取消）、结构化失败出口、发送三态、LLM 请求级超时与脱敏 cause 三元组及 OneBot 正常关机降噪（留证见 [v0.7.4.1_release_report.md](release/v0.7.4.1_release_report.md)）。
5. **8 维拟真情绪味道层与安全治理已发布（v0.7.5，schema v10）**：已落地纯计算 `affect_flavors.py`（3 条表驱动阶段链 + 单链互斥 + 习惯化/告别闭合/离线空白只读护栏 + `AffectReadonlySummary` 只读契约）、`schema v10` 窄字段落盘与回滚演练、`ExecutionGuard` 8 步 AI 工具能力门禁、双层单向合规 SSRF/防 DNS Rebinding 防护（`core/network_guard.py` + `integrations/common/url_safety.py`）、场景自适应 `thinking_level`、0-Token `AutoWebSearchCoordinator`、4 项离线回归指标 `core/eval_metrics.py` 与主人私聊 5 段 `/看板`（归档施工书见 [v0.7.5_affect_flavors_and_safety_governance_plan.md](archive/v0.7.5_affect_flavors_and_safety_governance_plan.md)，留证见 [v0.7.5_release_report.md](release/v0.7.5_release_report.md)）。
6. **独立桌面载体已发布，后续体验轨按远景重排（`v0.8.0 ✅` → `v0.8.1–v0.8.3` → `v0.9.0` → `v1.0.0`）**：`v0.8.0`（已发布，归档施工书见 [v0.8.0_desktop_companion_plan.md](archive/v0.8.0_desktop_companion_plan.md)，留证见 [v0.8.0_release_report.md](release/v0.8.0_release_report.md)）已正式落地根目录独立 `Desktop/`（Tauri v2 纯 2 窗）陪伴桌宠 + `src/adapters/desktop/` `127.0.0.1` Bearer 桥接 + 6-Tab 星轨主人控制中心（含 8 维情绪实时强度、活体记忆审批流、105 动作全激活、0-Token 打字机气泡与番茄钟），并正式退役 `tools/alpha_panel/`。后续安排（2027-01-02 按远景重排，以 [ROADMAP.md](ROADMAP.md) 为准）：
   - 先借桌宠完成 1–2 周 `v0.7.5` 情绪实盘观察；同期在工程轨推进中枢瘦身与单轮决策追踪。
   - 体验轨依次进入 `v0.8.1`（Reverie：见闻口袋、顺嘴带出、EMA 轻拉一把、长缺席收敛）、`v0.8.2`（模糊回忆、铭刻、时光手记）、`v0.8.3`（非像素桌面信号、轻量 ToM、SN 快通路、缝隙探头）。
   - 再到 `v0.9.0` Anamnesis（开放生命档案、迁移醒来演练、断网轻盈模式），最后 `v1.0.0` Eos。
   - 看屏 OCR 场景（复用 `CropRegion` / `recognize_region()`）与重型多模态（`SenseVoice-Small` / `CLIP` / `Reranker` / 本地 LLM）改为 1.x 外置可选插件，不常驻核心。
   - B 站读侧升格为见闻来源，写侧（实弹发评）冻结；实弹观察待账号恢复后补采。
