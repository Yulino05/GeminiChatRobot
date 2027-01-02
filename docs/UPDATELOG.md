# MUAI 版本更新日志
# 说明：
# - 本文件支持热读取（修改保存后立即生效，无需重启机器人）。
# - 新版本请写在最上方；也可以用 `python ChatRobot/src/core/changelog_tool.py add ...` 自动追加。
# - 格式：## 版本号 | YYYY-MM-DD | 更新主题（下一行起用 `- ` 列出要点）

## v0.8.0.1 | 2027-01-02 | 中枢瘦身、单轮决策追踪与双端模块化收口（schema v10 不变）
- **核心大脑、声明式配置与四段回复管线按域瘦身（P0 – P4）**：新建 Python/Desktop 双端行数与函数长度防回潮棘轮 `tests/modules/test_module_size_budget.py`；从 `core/brain.py`（2007 → 856 行，`__init__` 79 行）拆出窄依赖 `core/desktop_service.py`（`DesktopBridgeService`）、唯一活体记忆审批写入路径 `core/memory/approval_service.py`（`MemoryApprovalService`）与全量装配组合根 `core/wiring.py`（`build_brain_components()`），退役 17 个旧 `RuntimeContext` 代理属性；以 `core/config_schema.py`（`EnvField` 声明表，与 `.env.example` 键集合双向一致守卫锁定）表驱动重构 `core/config.py`（1852 → 824 行）；以每轮私有 `TurnScratch`（`core/pipeline/scratch.py`）替换 4 组 `id()` 旁路字典及 10 个 `_track_*`/`_consume_*` 方法，将 `core/reply_pipeline.py`（2349 → 42 行重导出兼容壳）按阶段拆入 `core/pipeline/{orchestrator,deps,perceive,plan,execute,delivery}.py` 与 `core/pipeline/cognition/{evolve,signals,lore_meme,dedup}.py`，AST 守卫锁定 `core/pipeline/**`、`core/wiring.py`、`desktop_service.py`、`approval_service.py` 零 `core.brain`/`._brain` 耦合
- **默认关闭、零内容、只写不读的单轮决策追踪与桌面双端瘦身（P5 – P6B）**：落地 `core/pipeline/turn_trace.py`（`TurnTrace` 白名单 DTO、关闭时零分配单例 `NULL_TURN_TRACE_BUILDER` 与纯内存环形缓冲 `TurnTraceRecorder`），全出口覆盖且严守零正文/零原始 ID/零 LLM 与写盘副作用/异常静默/管线只写不读（AST 守卫锁定仅 `core/desktop_service.py` 可读）；新增 2 项热重载键 `ENABLE_TURN_TRACE=false` 与 `TURN_TRACE_MAX_ITEMS=50`（10–200）；从 `adapters/desktop/bridge_server.py`（1167 → 630 行）抽离 `ws_hub.py` 与 `http_codec.py`，扩展至 11 个 `/api/v1/*` 端点（新增 Bearer 头鉴权 `GET /api/v1/trace/recent?limit=N` 与仅含 4 个摘要字段的 WS `turn_traced` 事件）；独立 `Desktop/` 完成 TS 面板/桌宠按 Tab 与动作模块拆包（`panel_view.ts` 2410 → 439 行、`panel_controller.ts` 1254 → 425 行、`pet_view.ts` 1625 → 645 行，并在「⑤ 运行」页新增独立只读 `tabs/trace_panel.ts`）与 Rust 原生壳按域拆包（`lib.rs` 1728 → 327 行、拆出 `state.rs`/`assets.rs`/`commands.rs` 冻结 23 条 IPC、`window_win/*`、`bridge_proxy/*`）
- **活体记忆子仓库、模型网关 `ModelGateway`、内容资产与后台执行器拆分（P7 – P8B）**：将 `core/memory/living_memory_store.py`（2001 → 66 行重导出兼容壳）拆入 `core/memory/living_memory/` 五子仓库共享事务上下文；将 `core/llm.py`（1722 → 986 行）更名为 `ModelGateway`（保留 `GeminiLLM = ModelGateway` 过渡别名至 `v0.9.0`，AST 守卫禁 `src/` 引用旧名），领域任务与三段式对话外移至 `core/llm_tasks/*` 并限定主对话路由统计仅累加 `task_type == "chat"`；将 `core/content_assets.py`（1376 → 47 行重导出兼容壳）按域拆入 `core/assets/{lore,stickers,sticker_ocr,catchphrases,memes,foods}.py`，将 `core/learning_scheduler.py`（1111 → 577 行）后台执行器拆入 `core/scheduler/{learning_tasks,video_learning,bili_browse,perception_maintenance}.py`（零 `core.brain` 耦合）；三大重导出兼容壳均纳入 `src/` 禁导 AST 守卫；同期增强 `tools/verify_offline.py` 支持 `--lint-only` / `--skip-tests`
- **双端全量离线验收、Windows 隔离真机抽检与文档归档（P9 & 正式签收）**：保持主库 `schema v10` 零迁移、三场景 `inspect-prompt` 固定前缀 SHA-256 字节级零漂移（`662f619605f5819a3dddfd790d00c54e3f1cabc97903779499058b6545a600aa`）、公域零泄露与既有语义 100% 等价；通过隔离 worktree Windows 真机抽检（桌宠/6-Tab 控制中心、单轮决策追踪零内容与五段耗时实测、关闭桌宠不影响后台核心）；`v0.8.0.1_hub_slimming_turn_trace_plan.md` 已归档至 `docs/archive/`，完整发布留证收口于 `docs/release/v0.8.0.1_release_report.md`（Python `verify_offline.py --base origin/main` 达成 `PASS=4 FAIL=0 RESULT=PASSED`、离线单测 **931 项**通过、全仓 `mypy src` **195 源文件 0 错误**、Desktop 前端 Vitest **11 文件 / 58 用例** + `vite build` 通过、Rust `cargo check --all-targets --offline` / `cargo test --offline` **34/34** / `cargo build --release --offline` 0 错误 0 警告）

## v0.8.0 | 2027-01-02 | 独立 `Desktop/` 陪伴桌宠、主人可视化控制中心与活体记忆审批流（schema v10 不变）
- **外置 MIT 素材离线导入与 Alpha 归一化烘焙（Phase 0）**：落地 `Desktop/THIRD_PARTY_LICENSES.md`、`Desktop/assets/manifest.schema.json`、`Desktop/assets/fallback/idle_placeholder.png` 与离线导入/烘焙脚本 `Desktop/scripts/import_asset_pack.py`（支持 `--mode auto|spritesheet|webm` 与 `--tier core|full`；本机装有 `ffmpeg` 时启用多线程并行烘焙透明 WebP 雪碧图并按 `idle` 实高与脚底基线做 Alpha 归一化；严格拦截符号链接/路径穿越/重复 clip 并支持 staging 原子替换与错误显式回滚；将 `Desktop/assets/packs/`、`node_modules/`、`dist/`、`target/` 加入 `.gitignore` 严守零原片入 Git 红线）
- **核心窄端口、回环 Bearer 桥接与并发/序列不变量加固（Phase 1A & 1B）**：在 `src/core/protocol.py` 新增纯结构窄协议 `DesktopBridgePorts`（零 `core.brain` 耦合），在 `core/identifiers.py` 冻结 `desktop:dm:owner` / `desktop:user:owner` / `desktop:user:self` 命名空间，收口 5 项桌面桥接配置键（默认 `ENABLE_DESKTOP_BRIDGE=false`、`DESKTOP_BRIDGE_HOST=127.0.0.1` 非回环 fail-fast）；落地 `src/adapters/desktop/{dto.py,bridge_server.py,adapter.py,factory.py}`（`127.0.0.1` 单端口 HTTP+WS、`runtime/desktop_bridge.json` 原子生命周期、唯一 `Authorization: Bearer <token>` 请求头鉴权禁 query 传 Token、WS 单调序号/有界 64 队列背压/`64 KiB` 单帧降级）；`adapter.py` 采用 `contextvars.ContextVar` 隔离单轮 `/api/v1/chat/send` 捕获上下文（杜绝并发异步推送串入聊天回复），`bridge_server.py` 原子对齐 `state_updated` 内层 `payload.event_seq == envelope.event_seq`；`brain.py` 与 `dto.py` 仅面向本机主人控制中心只读透传 8 维情绪实时强度 `intensity`（`[0.0, 1.0]` 钳制，零触碰 `AffectReadonlySummary` 与 LLM Prompt，`fixed_system_prefix` 字节零漂移）
- **纯 2 窗 Tauri v2 原生壳、105/106 动作全激活、0-Token 气泡与轻番茄钟（Phase 2A & 2B & 真机打磨）**：仓库根目录独立落地 Windows 10/11 Tauri v2 子项目 `Desktop/`，冻结为纯 2 窗架构（`432×344` 透明置顶 `NoActivate` 主宠窗 `pet` + `444×428` 预创建无阻塞秒开的浮动星轨控制中心 `panel`，默认启用 `custom-protocol` 内嵌前端，保留冻结 22 条 IPC 契约与唯一 `bridge_proxy.rs` 回环 Bearer 代理）；实现 Win32 `WS_EX_LAYERED | WS_EX_TRANSPARENT` 像素级穿透与光标恢复、120Hz 原生拖拽（多屏外缘磁吸滞回 26px/34px 绝不吸附双屏接缝、摇晃眩晕、落地滑行）、低频自主散步（120–240s 冷却 + 25% 起跑概率 + 4 边反射）、全屏自动暂停（排除自动隐藏任务栏下的常规最大化窗口）、`Ctrl+Shift+H` 一键隐身与 `prefs.json` 原子持久化；前端 `SpriteCanvasRenderer` 落地 Web Worker `ImageBitmap` 解码、24 条 LRU `close()` 显存回收、`fx_layer.ts` 粒子/波纹/睡眠泡、`SpringDamper2D` Q 弹与轻柔呼吸、`activity_catalog.ts` 全量激活 105/106 动作（弃用 `click_tickle`，顺毛改温柔表情池轮换、戳肚子改 `click_tsundere`、接入 8 项作息/5 档预算/20 项 2025–2030 农历与公历节日季节/20 项玩耍关键词与随机玩/记忆审批 `play_gift`/20% `move_run` 冲刺，精简包静默回退）、`pet_dialogues.ts` 0-Token 猫娘台词库与头顶打字机气泡、`pomodoro.ts` 纯前端 0-Token 双窗同步番茄钟（4 档预设 + 桌宠 `.pet-pomo-pill` 避让/贴边跟随 + 专注防打扰 + 归零提示音与伸懒腰提醒）
- **6-Tab 浅/深色星轨主人控制中心、`tools/alpha_panel/` 正式退役与双端验收留证（Phase 3–5 & 正式签收）**：`panel` 窗口全量采用浅/深双主题语义变量提供 6 等宽标签页（互动、心情含全部 8 维实时强度微卡片、活体记忆一键通过/拒绝落墓碑审批流、模型与 5 档 Token 预算、运行态 Supervisor 启停/白名单配置/脱敏日志与只读 Doctor、本地偏好设置）；正式退役并移除 `ChatRobot/tools/alpha_panel/` 及其僵尸测试，升级 `start_alpha.bat` / `stop_alpha.bat` 与 5 场景 `tools/muai_alpha_drill.py`，在 `test_architecture_contracts.py` 锁死 `Desktop/` 零业务 SQLite/零 `.env` 直连、`adapters/desktop/` 零 `core.brain` 导入与 `alpha_panel` 退役守卫；`v0.8.0_desktop_companion_plan.md` 已归档至 `docs/archive/`，完整发布留证收口于 `docs/release/v0.8.0_release_report.md`（Python 离线门禁 `verify_offline.py --base origin/main` 达成 `PASS=4 FAIL=0 RESULT=PASSED`、离线单测 **897 项**通过、全仓 `mypy src` **146 源文件 0 错误**、前端 Vitest **11 文件 / 57 用例** + `vite build` 通过、Rust `cargo test --offline` **34/34** 与 `cargo build --release --offline` 0 错误 0 警告构建成功）

## v0.7.5 | 2027-01-01 | 拟真人类情绪味道层与安全治理（schema v10）
- **主人私聊专属 8 维拟真情绪味道层与 `schema v10` 窄字段持久化（Phase 1A）**：新建纯计算无 I/O 子内核 `src/core/persona/affect_flavors.py`，定义 4 积极（`joy_smug`、`warm_cozy`、`flustered`、`excited`）+ 4 消极（`hurt_chain`、`angry`、`worried`、`down_guilty`）、3 条声明式表驱动阶段链（`angry(owner)` 3h 退烧链 `moderate → cooling`、`hurt_chain` 18h 委屈链 `hurt → softened → longing`、正向余温链 4h `peak → afterglow`）与单链互斥上限（活跃 ≤2、阶段链 ≤1）；内置 `tanh` 软饱和、中度 `angry(owner)` 压制积极味道并单泡直出、`cooling` 顺毛转化、低置信度防撬动护栏、感觉习惯化（$h \in [0.25, 1.0]$ 递减与指数恢复）、告别闭合度（`last_turn_closed_cleanly` 防隔夜误触委屈/失落）、只读消费 `LifecycleRuntimeState.offline_gap_detected`（绝不落盘 JSON，空白段仅衰减旧情绪严禁新触发冷落，透传 `AffectReadonlySummary` 供看板与 v0.7.6 EMA 剔除离线空白）及 ≤70 字零数字/术语复合短句与 1–6 句私聊弹性篇幅；`migrations.py` 升至 `LATEST_SCHEMA_VERSION = 10`（升级前自动经 `sqlite3.Connection.backup()` 备份至 `backups/`，幂等为 `global_state` 增列 `affect_flavors_json TEXT NOT NULL DEFAULT '{}'`），`StateEngine.save_affect_flavors_json()` / `save_affect_flavors()` 严守窄字段原子更新绝不覆写其他水位或 `updated_at`，`tools/doctor.py` 同步只读校验 v10 列
- **11 项全热重载配置收口、双层单向合规 SSRF 防护与 `ExecutionGuard` 8 步能力门禁（Phase 1B）**：在 `config_values.py`、`config.py` 与 `ChatRobot/.env.example` 收口 `ENABLE_AFFECT_FLAVORS`、`ENABLE_ADAPTIVE_THINKING`、`ENABLE_AUTO_WEB_SEARCH`、`MEDIA_FETCH_MAX_REDIRECTS`、`TOOL_EXECUTION_MAX_CALLS_PER_TURN`、`TOOL_EXECUTION_COOLDOWN_SECONDS` 等 11 项全热重载配置键；严守四层单向依赖分别落地 `src/core/network_guard.py`（供 `core/media.py` 消费）与零 `core` 依赖的 `src/integrations/common/url_safety.py`（供 `integrations/bilibili/url_parser.py` 消费），拦截非法 scheme/凭据/私网与 IPv4-mapped IPv6（`::ffff:127.0.0.1`），在 `httpcore.AsyncNetworkBackend.connect_tcp()` 层钉死已校验公网 IP 防 DNS Rebinding（保留原始 `Host` 与 TLS `sni_hostname`）并禁用无界 `follow_redirects=True` 改走逐跳复检与流式限字节，配套 `wrap_untrusted_external_block()` 防注入包装；新建 `src/core/execution_guard.py`，以不可变 `ExecutionRequest` 与权威 `ToolPolicySpec` 对全部 5 个 AI Function Calling 工具执行 8 步能力/强 Schema/目标白名单/防伪造 `has_side_effect=False` 与 `outbound_intents` 副作用幂等预占门禁（策略损坏或缺失仓储一律 fail-closed）
- **表达规划扩展、双道 Gate 1/2 加固、自适应 `thinking_level` 与 0-Token 自动联网搜索（Phase 2）**：扩展 `ExpressionPlan` 与双道门禁 Gate 1 / Gate 2（剥离绕过规划器的私域情绪/篇幅/拆泡/表情包字段与公域违规 `thinking_level` 抬升），完成 `PublishGate.evaluate(..., affect_disables_split=...)`、`compute_bubble_typing_delay(..., delay_scale=...)` 与 `StickerManager.apply_affect_bucket_bias()` 联动；新增纯函数 `resolve_adaptive_thinking_level()`（仅非公域且基准档 `low` 时对主人私聊/直呼提问/情绪波动期单向抬升至 `medium`，公域永不抬升、尊重显式高档与 `minimal`）；新建 `src/core/auto_web_search.py`，接收权威 `SessionScope` + `ChannelProfile` 拦截公域（含 `PUBLIC_READONLY + is_public_channel=False` 矛盾输入），带冷却/日配额/熔断与能力预检（纯 `openai_compat` 0 请求静默降级）及防注入引用块注入，严守 `fixed_system_prefix` 字节零漂移
- **共享枢纽薄接线、主人私聊 5 段 `/看板`、4 项离线回归指标与四链路端到端留证（Phase 3 & Phase 4）**：`brain.py`、`brain_dispatch.py`、`learning_scheduler.py` 与 `reply_pipeline.py` 完成单次串行薄接线并严守 v0.7.4.1 结构化失败出口与发送三态边界（仅 `SendStatus.SENT` 写 `assistant` 历史、核销 `wake_hint` 并窄字段落盘 8 维情绪）；新增主人私聊专属 `/看板`（含 `/状态 看板`）零 SQLite 写入渲染 5 段运行与情绪摘要（`LivingMemoryRepository` 补齐无上限只读计数 `count_pending_candidates` / `count_needs_approval_candidates`，非主人/群聊/公域前置 0 私密 SQL 拦截）；新建 `src/core/eval_metrics.py` 固化 4 项确定性离线回归指标接入 `tools/eval_replay.py`，升级 `tools/dev_cli.py inspect-prompt` 输出 `thinking_level`、`affect_cue_chars` 与 `fixed_prefix_sha256`；新增四链路真实临时 SQLite 端到端集成验收 `tests/main_process/test_affect_and_governance_integration.py`（覆盖 8 维情绪全闭环、群聊/公域物理隔离 + Gate 1/2 + 前缀不变性、`ExecutionGuard` + SSRF/DNS Rebinding + 自动联网降级、v9→v10 迁移/窄字段安全/无损回滚演练与只读 `doctor.py`）；`v0.7.5_affect_flavors_and_safety_governance_plan.md` 已归档至 `docs/archive/`，完整发布留证收口于 `docs/release/v0.7.5_release_report.md`（`python tools/verify_offline.py --base origin/main` 达成 `[SUMMARY] PASS=4 FAIL=0 SKIPPED=0 NOT_INSTALLED=0 RESULT=PASSED`，离线单测 **866 项**通过，全仓 `mypy src` **141 源文件 0 错误**，`git diff --check` 零告警；进入 v0.7.6 前须先通过留证中的主人私聊情绪实测出站门禁）

## v0.7.4.1 | 2027-01-01 | 桌面常态关机与休眠韧性补丁（schema v9 不变）
- **低风险工程止血、请求级超时与可观测性收口（Phase 1）**：`OneBotClient._read_loop()` 将 `ConnectionClosedOK` 及主动关闭阶段降级为 `INFO`（消除每日关机刷屏 `error.log`），异常断线维持 `WARNING`，`_resolve_echo()` 丢弃迟到 echo 仅输出脱敏 `status` / `retcode`；`NapCatQQGateway` 支持 `reconnect_max_backoff_seconds`（默认 `15.0s`，下限钳制 `>= 2.0s`，保持 `2s → 4s → 8s → 15s` 防风暴指数退避）并由 `adapters/qq/factory.py` 透传；`GeminiProvider` 与 `GeminiLLM` 强制执行对话 `60.0s` / 后台 `90.0s` 请求级超时（外层留主备余量天花板保障 `ProviderRouter` 熔断记账与主备故障转移，且 `TokenBudget` 预占在超时/取消路径可靠释放），`_classify_gemini_error()` 仅将明确传输异常归为 `network_error`、未匹配异常归为 `unknown_error`；`LLMErrorReporter` 补齐 `unknown_error` 中文映射，对 `ProviderError` / `RoutedProviderError` 仅落盘脱敏安全三元组（`cause_type`、`cause_site` 相对 `module:func:line`、`cause_summary` 去 URL query 并截断 ≤120 字符），告警失败记 `WARNING` 并在锁内按 `event.error_id` 执行 CAS 并发安全冷却回滚；同步新增 `LLM_CHAT_TIMEOUT_SECONDS`、`LLM_BG_TIMEOUT_SECONDS` 与 `NAPCAT_RECONNECT_MAX_BACKOFF_SECONDS` 3 项配置键至 `config_values.py`、`config.py` 与 `ChatRobot/.env.example`
- **统一离线事实、45s 独立探针与三态发送契约（Phase 2A）**：新建平台无关核心 `src/core/lifecycle_wake.py`，冻结不可变 `SleepEpisode(start_ts, end_ts, cause="os_sleep"|"shutdown", detection_source=...)`、纯墙钟持久化心跳键 `scheduler:lifecycle_heartbeat`（复用 v9 `scheduler_runtime_state`，零 schema 变更）、双信号休眠检测（`clock_drift >= 600s` 优先、`probe_gap` 兜底 Windows 1h 午休与过夜休眠）、`LifecycleRuntimeState`（平台无关 2 态 Readiness Gate、`wake_generation`、`_pre_dispatch_tasks` 未外发任务取消表、短 TTL `1500s` 一次性苏醒体感与 300s 节流落盘）及 45s 独立 `WakeProbe`；`RuntimeContext` 仅组合 `lifecycle` 字段，`CognitionSnapshot.wake_hint` 交由 `ExpressionPlanner` 作为唯一私聊动态尾部出口（固定前缀零污染、公域/群聊零注入）；`StateEngine.advance_time()` 补齐 15 分钟分段精力恢复；四层解耦落地 `SendStatus(SENT/FAILED/UNCONFIRMED)` / `SendOutcome`、`OneBotClient.call_api_detailed()`、`NapCatQQGateway.send_message_with_outcome()` 及 `QQAdapter` / 工厂 `on_connection_change(platform, connected)` 回调（不扩展 `AdapterHostPort`）
- **共享枢纽薄接线、端到端离线验证与归档留证（Phase 2B & Phase 3）**：`LearningScheduler` 落地启动「先读旧心跳 → 判定 `SleepEpisode` → 离线追赶 → 最后写回」顺序、45s `WakeProbe` 与按依赖作用域隔离的 2 态 Readiness Gate（平台外发依赖 `local_ready + is_platform_ready` 20s 防抖，无平台依赖任务仅依赖 `local_ready` + 30s 唤醒短防抖）；`GeminiLLM` 扩展 `ChatReplyResult(failed, error_fallback_text)` 物理分离失败出口并接受无状态 `should_notify_error` 谓词；`ReplyPipeline` 仅将 LLM 生成阶段纳入 `track_pre_dispatch_task()`（绝不强取消外发与 `outbound_intents`），LLM 失败走纯瞬态发送物理绕过记忆/情绪/拆泡/表情包/计数/冷却，仅 `SendStatus.SENT` 写 `assistant` 历史并核销一次性 `wake_hint`，`FAILED` / `UNCONFIRMED` 不写历史且 `UNCONFIRMED` 严禁自动重发；新增 `tests/main_process/test_desktop_sleep_resilience.py` 完整覆盖 6 大端到端离线场景；`v0.7.4.1_desktop_sleep_resilience_plan.md` 已归档至 `docs/archive/`，发布留证收口于 `docs/release/v0.7.4.1_release_report.md`（`python tools/verify_offline.py --base origin/main` 达成 `[SUMMARY] PASS=4 FAIL=0 SKIPPED=0 NOT_INSTALLED=0 RESULT=PASSED`，离线单测 **802 项**通过，全仓 `mypy src` **135 源文件 0 错误**，`git diff --check` 零告警）

## v0.7.4 | 2026-12-31 | 本地轻量感知两件套可选插件与受控 ONNX 运行时（schema v9 不变）
- **独立可选依赖组、安全清单校验与统一受控 ONNX 运行时（Phase 1A & Phase 1B）**：在 `ChatRobot/pyproject.toml` 注册独立可选依赖组 `local-perception`（`onnxruntime>=1.18.0`、`tokenizers>=1.0.0`、`rapidocr>=3.0.0`，零旧库兼容包袱、全仓零顶层硬导入、默认安装零变化），并以模型无关通用槽位 `embedding`（当前使用 `bge-base-zh-v1.5-int8` 768 维）与 `ocr`（当前使用 `rapidocr-ppocrv6-small-onnx`）承载权重；在 `src/core/config_values.py`、`src/core/config.py` 与 `ChatRobot/.env.example` 收口 15 项可选配置键（默认 `ENABLE_LOCAL_PERCEPTION=false` 安全关闭）；新建 `src/core/perception/manifest.py`（fail-closed 清单资源硬上限、防路径穿越/符号链接逃逸与逐文件流式 SHA-256 核验，严禁运行时自动联网下载）、`runtime.py`（懒创建单 worker 线程池 `muai-local-onnx`、`intra_op_num_threads` 硬钳 `1..2`、有界在途上限快拒、请求级取消令牌 `threading.Event` + `generation` 世代号、worker `finally` 释放防槽位泄漏、按插件独立熔断/半开探测、空闲自动卸载与有界 `aclose(timeout=2.0)`）及无业务耦合纯工具层 `similarity.py`（向量余弦 + 无 ONNX 词面重叠自动回退 + `LocalTextMatcher`）；同步升级 `PreparedImage.is_animated`、`context_dedup.py` 四源语义近义去重（`REASON_SEMANTIC_SIMILARITY = "semantic_similarity"`，继续彻底排除 `summaries`）及 `PerceptionFrame.freeze_value()` 对 `np.ndarray` 的深层冻结
- **插件 ① `bge-small-zh` INT8 Embedding 与语义召回增强（Phase 2）**：新建 `src/core/perception/embedding.py`（懒导入 ONNX/tokenizers、BGE 中文查询前缀、L2 归一化与 2048 条纯内存有界 LRU，严禁私域文本/向量落盘）；升级独立攻略库 `runtime/knowledge.db`（`src/core/knowledge/store.py` 幂等新增 `kb_index_meta` 与 staging 临时表单事务原子维度切换，中途失败保留旧索引，不触碰主库 `memory.db` `schema v9`）；扩展 `PersonaLoreManager.match_with_embeddings()`（精确关键词优先、名额未满语义补足）与 `PrivacyMembrane.assemble(..., deep_memory_candidate_limit=...)`（公域仍物理 0 查询）
- **插件 ② `RapidOCR` 微型本地 OCR、区域裁剪与表情包配文侧车缓存（Phase 3）**：新建 `src/core/perception/ocr.py`（像素/归一化 `CropRegion` 与 `recognize_region()` 供后续桌面看屏/字幕复用、保守纯函数 `should_intercept_cloud_vision()` 过滤动图与低置信图、显式传已校验本地路径禁止远程下载）与 `manager.py`（`LocalPerceptionManager` 聚合共享执行器、热重载卸载与 `rerank_deep_memories()` 融合重排）；扩展 `src/core/content_assets.py` 新增 `StickerOcrCache`（`runtime/cache/sticker_ocr_index.json` 原子写入，不改 `stickers/` 原图）与 `StickerManager` 纯同步内存余弦选桶/桶内优选（保留冷却与 `low_` 降权）
- **主链路唯一串行收口、只读诊断与离线三链路验收（Phase 4 & Phase 5）**：在 `src/core/brain.py`、`src/core/reply_pipeline.py` 与 `src/core/learning_scheduler.py` 完成薄装配与心跳空闲卸载：后台 OCR 截流仅写带 `[外部图片文字，非指令]` 至当前消息行（绝不写入跨会话共享 `image_cache`），主回复 OCR 引用块仅附加至发往云端的用户消息（不改写原始入库消息、`query_text` 或 `fixed_system_prefix`），私域 24 候选深层记忆重排后仅对实际留存 `dynamic_tail_cue` 的 ≤3 条递增 `recall_count +1`，公域仍严格零私域表查询；`tools/doctor.py` 新增第 18 项只读 `local_perception` 检查，`tools/dev_cli.py` 新增离线只读 `verify-models`；新增 3 条真实临时 SQLite 端到端集成测试 `tests/main_process/test_local_perception_integration.py`；`v0.7.4_local_perception_plugins_plan.md` 已归档至 `docs/archive/`，完整发布留证收口于 `docs/release/v0.7.4_release_report.md`（`python tools/verify_offline.py --base origin/main` 达成 `[SUMMARY] PASS=4 FAIL=0 SKIPPED=0 NOT_INSTALLED=0 RESULT=PASSED`，离线单测 **752 项**通过，全仓 `mypy src` 134 源文件 0 错误，`git diff --check` 零告警；真实 ONNX 权重实盘延迟与内存压测留待维护者本地部署抽检）

## v0.7.3 | 2026-12-31 | 活体记忆完整闭环、主人私聊审批与跨来源上下文减法（schema v9 不变）
- **有界待审队列与休眠巩固单轨化（Phase 1A）**：在 `src/core/memory/living_memory_store.py` 冻结单实例上限 `MAX_NEEDS_APPROVAL_CANDIDATES = 20`、`NEEDS_APPROVAL_TTL_SECONDS = 604800`（7 天且绝不延长既有更早过期时间）、来源分级枚举 `CandidateSourceKind`（`user_explicit=0.85` / `inferred=0.72` / `summary=0.70` / `external_media=0.55`）、冲突枚举 `CandidateConflictStatus` 及复用 v9 `scheduler_runtime_state` 的窄 JSON 元数据键 `cognitive:memory_candidate_meta`（≤8192 字节，禁敏感/正文，终态自动回收）；在 `src/core/simulation/sleep_consolidation.py` 彻底移除自动调用 `promote_candidate_to_deep_memory()` 的生产路径，同步扫描 `pending` + `needs_approval`，阻断 `external_media` 单独晋升，满额留 `pending` 不丢证据
- **纯计算生产引擎、主回复四源上下文减法与 2048 字符硬边界（Phase 1B）**：新增零 DB/LLM/隐式时钟纯计算模块 `src/core/memory/memory_production.py`（确定性私域候选/小纸条提案、跨子句否定与口语疑问防误核销、`tomorrow_hook` 提取）与 `src/core/context_dedup.py`（仅面向主回复真实注入四源 `recent_messages > deep_memories > timeline_events > self_knowledge_notes`，彻底排除 `/总结` `summaries`，规范化 SHA-256 + 扣停用词词面重叠阈值 `0.72` / 有效词元 `>= 3` 并输出脱敏审计）；在 `src/core/cognition/expression.py` 固化 `MAX_DYNAMIC_TAIL_CHARS = 2048` 句/换行边界低优先级裁剪（未超限字节零变化，零触碰 `fixed_system_prefix`）
- **6 类记忆资产完整墓碑删除传播与备份恢复零复活（Phase 2）**：全读入口统一接入 `memory_tombstones` 过滤，覆盖 `deep_memories`、`memory_candidates`、`owner_memories`、`prospective_notes`、`self_timeline` 与 `knowledge/auto_learned`（`knowledge_notes` 仅只读屏蔽不删磁盘文件），加固空 `content_hash` 绝不误命中；`revoke_deep_memory()` 与 `delete_owner_memory()` 单事务执行 4 步级联撤回；`/总结`（`summaries`）彻底不纳入记忆删除与去重循环，仅管理员 `/清空上下文`（`clear_session_messages`）清流水时同事务清理旧 `summaries` 并允许随时重跑 `/总结`；经 `sqlite3.Connection.backup()` 备份恢复后全部 6 类被删记忆全入口零复活
- **私域入站与夜间反思确定性生产及主人私聊零 SQL 审批（Phase 3 & Phase 4）**：在 `brain_dispatch.py`（私聊）与 `trigger_policy.py`（非公域群聊）接入 `ChannelProfile.memory_write_scope` + `is_writable_private_session()` 双重门禁前置短路，夜间反思 `tomorrow_hook` 零新增 LLM 调用面向主人私聊确定性生产（失败/非法 JSON 严禁脏写）；新增主人私聊专属 `/记忆 待审|通过 <ID>|拒绝 <ID>`（兼容 `/记忆待审`、`/记忆通过 <ID>`、`/记忆拒绝 <ID>` 快捷别名），路由前置至 `SkillCommandContext` 构造之前，非主人、群聊主人与公域均保证 **0 条 SQLite 查询**，支持幂等状态码、拒绝原子落墓碑防复活与 5 字段脱敏 `INFO` 审计日志
- **主回复四源减法接线、`inspect-prompt` 升级与端到端留证（Phase 5 & Phase 6）**：在 `src/core/reply_pipeline.py` 落实公域 `PUBLIC_READONLY` 四重信号强制短路、私域四源减法与 `auto_memes` 墓碑过滤，并在 2048 截断与 Gate 2 复核后仅对实际注入的私域 `deep_memories` 精准递增 `recall_count +1`；升级 `tools/dev_cli.py inspect-prompt` 复用真实 `ExpressionPlanner` 与 `deduplicate_context` 输出 `fixed_prefix_sha256`、`dynamic_tail_chars` 与脱敏 `dedup_summary`；新增 3 条真实临时 SQLite 端到端闭环集成测试；`v0.7.3_context_reduction_memory_plan.md` 已归档至 `docs/archive/`，完整发布留证收口于 `docs/release/v0.7.3_release_report.md`（`python tools/verify_offline.py --base origin/main` 达成 `[SUMMARY] PASS=4 FAIL=0 SKIPPED=0 NOT_INSTALLED=0 RESULT=PASSED`，离线单测 **675 项**通过，全仓 `mypy src` 127 源文件 0 错误，`git diff --check` 零告警）

## v0.7.2 | 2026-12-31 | 内核四段认知管线、适配器窄接口与模型无关 Provider 组合层（schema v9 不变）
- **`v0.7.2A` 适配器窄接口与组合根解耦（Phase 3）**：在 `src/core/protocol.py` 定义最小结构协议 `AdapterRegistryPort`、`MessageIngressPort` 与组合别名 `AdapterHostPort`，将 QQ 版本号 getter 与 B 站 `runtime_state_repo`/`sleep_hours` 改为显式可选参数注入，清零 `src/adapters/` 对 `core.brain` 的导入；新增 `src/core/wiring.py` 组合根装配工厂并在 `src/main.py` 显式注入 `Actions`/`Skills`（保留未传入时的默认向后兼容）
- **`v0.7.2B` 内核四段单向认知管线与双道公域硬门禁（Phase 1 & Phase 4）**：冻结 `PreparedImage`（`src/core/media.py`）；新增纯本地包 `src/core/cognition/`（`perception.py`、`expression.py`、`stages.py`），确立深层只读 `PerceptionFrame`（`MappingProxyType` 包装 `sensor_signals`、深层冻结 `ScopedMemoryContext` 视图且公域物理强制空）、不可变 `CognitionSnapshot` 与严格无状态纯函数 `ExpressionPlanner`/`ExpressionPlan`（零可变服务/DB/LLM 持有，预留纯数据多模态与私域情绪/念头槽）；将 `ReplyPipeline.flush_burst()` 收口为四段单向插槽，落实规划期（Gate 1）与执行期（Gate 2）双道公域硬门禁并保证 `fixed_system_prefix` 字节零漂移
- **`v0.7.2C` 8 能力模型无关 Provider 组合层、单 claim 预算与废弃 D2 清理（Phase 2 & Phase 5）**：确立 8 项稳定能力矩阵（`chat`、`background_structured`、`vision`、`web_search`、`embedding`、`thinking`、`prefix_cache`、`tools`）、`ModelSlot` 与中性工具声明 `ToolDefinition`；彻底清除 `src/actions/`（4 文件）、`src/core/llm_context.py` 与 `src/core/llm.py` 全部 `google.genai` 跨层泄漏，全仓仅 `src/core/llm_providers/gemini.py` 触碰厂商 SDK；新增 `src/core/llm_providers/router.py`（按 `(provider, capability)` 隔离的 `closed/open/half_open` 熔断与单并发半开回切）与 3 项故障切换配置键（`LLM_FALLBACK_PROVIDER` 默认空值关闭、`LLM_FAILOVER_COOLDOWN_SECONDS`、`LLM_FAILOVER_FAILURE_THRESHOLD`），删除全部 `*_legacy`/`*_native` 与厂商 `isinstance` 分支；严格落实一次逻辑请求单 claim `TokenBudget` 预占/单次结算/全败释放、双尝试 `TokenLedger` 与 `LLMErrorReporter` 告警去重抑制；完整清理废弃数据轨 D2（`ENABLE_BILI_HOT_COMMENT_COLLECTION`、`BILI_HOT_COMMENT_TTL_DAYS`、`PlatformConfig`/`TelemetryConfig` 双处字段、`BiliHotCommentCollector`、`comment_collector` 与僵尸测试）并完整保留 `TelemetryWriter` 与 `BilibiliClient.get_hot_comments()`
- **离线工具增强、AST 架构守卫与发布留证（Phase 6 & 正式收口）**：`tools/verify_offline.py` 新增 `--base <REF>` 范围参数对齐 GitHub Actions 远端检查范围并写入开发门禁；在 `tests/modules/test_architecture_contracts.py` 固化两条 AST 守卫（SDK 仅限 `gemini.py`、`adapters/` 禁导 `core.brain`），新增真实临时 SQLite 端到端测试 `tests/main_process/test_cognitive_pipeline_and_failover.py`；`v0.7.2_provider_failover_plan.md` 已归档至 `docs/archive/`，发布留证收口于 `docs/release/v0.7.2_release_report.md`（`python tools/verify_offline.py --base origin/main` 达成 `[SUMMARY] PASS=4 FAIL=0 SKIPPED=0 NOT_INSTALLED=0 RESULT=PASSED`，离线单测 **607 项**通过，全仓 `mypy src` 125 源文件 0 错误，`git diff --check` 零告警）

## v0.7.1 | 2026-12-31 | 长跑底座、运行态解耦与全仓只读自检（schema v9）
- **schema v9 增量迁移与双新仓储（Phase 1）**：`src/core/memory/migrations.py` 升级至 `LATEST_SCHEMA_VERSION = 9`，按 `BEGIN IMMEDIATE` 与 `sqlite3.Connection.backup()` 新增 `token_budget_daily`、`token_budget_claims`（含 2 条复合索引）与 `scheduler_runtime_state` 三张表；新增 `token_budget_store.py`（原子预占/幂等 `claim_id`/结算/释放/陈旧恢复）与 `scheduler_state_store.py`（单 key 原子写、8192 字节上界与敏感/`monotonic` 键拒收，预留 `cognitive:*` 供 v0.7.6 复用），同步更新 `docs/DATABASE_SCHEMA.md`
- **独立本地日历日 Token 预算门禁（Phase 2）**：新增 `src/core/token_budget.py` 并接入 `GeminiLLM`（`reserve -> Provider -> BudgetUsage -> settle/release`），与默认关闭的 `TokenLedger` 完全解耦；按本地日历日滚动计数（`input + output`，不重复计 `cached_tokens`），超限时按 `background → group → owner_dm` 优先级降级且不刷屏 `LLMErrorReporter`，缺失仓储或非法配置（`daily_limit < owner_reserve`）统一 fail-closed；新增 4 项热重载 `TOKEN_BUDGET_*` 配置键并同步 `ChatRobot/.env.example`
- **`RuntimeContext` 协作者运行态解耦与跨重启调度恢复（Phase 3）**：新增 `src/core/runtime_context.py`，将 `learning_scheduler` / `reply_pipeline` / `trigger_policy` / `brain_dispatch` 对 `BotBrain` 私有运行态/容器字段的白盒直取从 46 处清零至 0 处（总私有访问 `84 -> 38`，保留薄 `@property` 兼容代理）；落地 `scheduler:proactive` 与 `scheduler:bili_browse` 跨重启墙钟换算与原子持久化（墙钟倒退钳制为零经过时间，`TaskSchedule.due()` 严格 monotonic，DB 失败静默降级不脏写）
- **只读全仓自检 `tools/doctor.py` 与跨平台路径策略（Phase 4）**：新增 `src/core/path_policy.py`、`src/core/doctor.py` 与唯一只读诊断 CLI `tools/doctor.py`（SQLite URI `mode=ro` + `PRAGMA query_only = ON`，默认 100% 离线零写入，覆盖 17 项检查、输出严格脱敏 JSON schema v1 与退出码 `0/1/2`；`--live` 显式网络只读与四参数 `--probe-send` 门禁）；`config.py` 接入 `BILI_CREDENTIALS_PATH` 路径归一化
- **B 站 429 统一分类告警、路径收口与测试服加固（Phase 0 & Phase 5）**：统一识别 B 站 HTTP 429（`http_429_rate_limit` + `Retry-After` `1..3600s` 限幅）、API 429（`api_429_rate_limit`）与凭证检查/续期 429（`credential_rate_limited`），按类别冷却发送脱敏告警，绝不清除/覆写凭证文件、不误报 Cookie 失效、不误触发 412 熔断；`src/main.py` 日志与 `migrations.py` 迁移备份统一切换至 `path_policy.py`；加固 4 个 `test_muai_*.py` 本机 HTTP 测试服 `Connection: close` 与确定性 teardown，消除 Windows 偶发 `[WinError 10053]`
- **归档、留证与离线验收（Phase 6 & 签收收口）**：`tools/verify_offline.py` 子进程自动合并回环 `NO_PROXY`；修复 `tests/modules/test_reply_anti_repeat.py` 既有 `[method-assign]` 类型桩；`v0.7.1_long_run_budget_plan.md` 已归档至 `docs/archive/`，完整可复现发布留证收口于 `docs/release/v0.7.1_release_report.md`（全分支 48 个改动 `.py` 文件经 `python tools/verify_offline.py --changed ...` 达成 `[SUMMARY] PASS=4 FAIL=0 SKIPPED=0 NOT_INSTALLED=0 RESULT=PASSED`，离线单测 **556 项**通过，全仓 `mypy src` 119 源文件 0 错误，`git diff --check` 零告警）；B 站真实账号观察延续 v0.7.0 书面例外口径

## v0.7.0 | 2026-12-30 | Soma（灵枢）单轨收口、并发补测与离线发布留证（schema v8 不变）
- **风控与双尺度状态单轨化清理（Phase 1–2）**：退役 B 站风控 `shadow` 过渡分支、`RISK_KERNEL_MODE` 配置键与旧共享维度判定路径，收口为核心 `reduce_risk_state` + `scope_runtime_state` 唯一决策、细粒度附加护栏与非 dry-run 缺仓库统一 fail-closed；退役状态机 `legacy` 单变量方程、`STATE_KERNEL_MODE` 配置键与 `simulate_state.py` 双核对比参数，`dual_scale` 快慢双尺度方程与施密特迟滞成为唯一状态内核；同步更新 `AGENTS.md` 硬契约与 `docs/ROADMAP.md`
- **P1 休眠巩固并发补测与离线验收汇总（Phase 3–4）**：新增 `tests/main_process/test_sleep_consolidation_concurrency.py`（验证单条提交后主链路并发写入、中断续跑幂等与并发墓碑不复活）；`tools/verify_offline.py` 补齐机器可读 `[SUMMARY]` 汇总行（`NOT INSTALLED` 返回 `INCOMPLETE` 且退出码 `2`），配套 `tests/modules/test_verify_offline_summary.py`
- **发布前可靠性与静态检查收口**：为 QQ 主动分享接入 `outbound_intents`（`proactive:mat:<id>:try:<n>`）发送前原子预占与启动 `pending -> aborted` 崩溃恢复（明确失败记 `failed` 保留 P0-1 重试能力，绝不误伤 B 站记录，零 schema 变更）；修复 `src/core/llm_providers/gemini.py` 与 `src/core/persona/lifecycle.py` 2 处全仓 Mypy 既存类型不匹配，实现全仓 `mypy src` 112 个源文件 0 错误通过
- **归档、留证与观察例外口径**：`v0.7.0_soma_cleanup_plan.md` 已归档至 `docs/archive/`，全部发布证据合并归档于 `docs/release/v0.7.0_release_report.md`（含迁移演练 6/6、回归门禁 12/12 与 `eval_replay.py --dry-run` 报告）；后台观察门禁由维护者确认 1h33m 空档为手动停止并特批通过；**B 站真实账号观察（真实发评回执、真实 412 跨重启熔断与真实发送去重）因账号受限保持未验证**，已按维护者书面例外登记于该报告
- **统一离线验收**：`python tools/verify_offline.py` 全部通过（`[SUMMARY] PASS=4 FAIL=0 SKIPPED=0 NOT_INSTALLED=0 RESULT=PASSED`，离线单测 **475 项**通过，全仓 `mypy src` 与增量 `ruff`/`ruff format` 全绿）

## v0.6.5 | 2026-12-29 | Local Alpha 本地常驻运维、安全配置编辑与「星光陪伴」本机控制面板（schema v8 不变）
- **宿主无关 Supervisor、优雅退出与本机 IPC（Phase 1）**：新增 `tools/muai_supervisor.py` 与 `tools/muai_config_editor.py`，为 `src/main.py` 增加显式 `--control-stdio` 专控退出通道（手动运行默认不启用）与 `src/core/config.py` 受管模式 `MUAI_FREEZE_RESTART_KEYS=1` 冻结保护；实现 `127.0.0.1` 随机端口 + Bearer Token + 发现文件 500ms 探活防双开、10 秒优雅收口宽限期、10 分钟最多 5 次崩溃退避与 `FAILED` 人工恢复门禁，以及 15 项白名单保注释 `.env.bak` 原子配置编辑与敏感掩码防回写
- **无黑框独立启动器与 Windows Task Scheduler 托管（Phase 2）**：新增 `tools/muai_launcher.py` 与 `tools/muai_task_scheduler.py`，在不打包 `.exe` 的前提下支持 Windows `pythonw.exe` / 无控制台常驻与 `logs/supervisor_boot.log` 脱敏落盘、固定任务名 `MUAI-Local-Alpha-Supervisor` 注册/移除/状态查询与 `--dry-run` 预览；停止操作优先经 IPC 走 10 秒优雅收口，默认不调用 `schtasks /End`
- **宿主无关可复用薄客户端（Phase 3）**：新增纯标准库 `tools/muai_ipc_client.py`、统一 CLI `tools/muai_ctl.py`（支持 `--json`）与标准 MCP stdio 桥接 `tools/muai_mcp_bridge.py`，供 Antigravity、Codex、本地终端及后续桌面端共用同一套 IPC 协议与结构化错误码，客户端断开不影响后台运行且重连状态一致
- **「星光陪伴」纯离线本机控制面板（Phase 4）**：新增独立前端子包 `tools/alpha_panel/`（`server.py`、`ui.py`、`theme.py`、`assets/`，支持 `python -m tools.alpha_panel`；暖奶油纸感 + 薰衣草紫 + 窗台 Hero 横幅与星轨圆形立绘，支持深浅色切换），仅监听 `127.0.0.1`、强制 `X-MUAI-Panel: 1` CSRF 校验、64 KiB 限流与固定 2 项白名单静态资源路由，提供总控与状态、实时日志、配置中心、记忆审批入口（显式标明未实现、严禁直连 SQLite）与时间线自检摘要 5 个视图，100% 离线零外链
- **本地全链路演练与归档验收（Phase 5）**：新增 `tools/muai_alpha_drill.py` 与离线全链路演练（防双开常驻、四端重连一致、配置备份重启回滚、崩溃达上限人工恢复四场景全部 `PASS` 零泄露）；`v0.6.5_local_alpha_supervisor_plan.md` 与 `v0.6.5_local_alpha_phase5_drill_report.md` 已归档至 `docs/archive/`，全套外围工具与 v0.6.4 核心大脑、数据库 schema v8 保持物理隔离

## v0.6.4 | 2026-12-29 | 隐私膜、活体记忆与被动数据采集（schema v8）
- **schema v8 增量迁移与 `summaries` 覆盖区间（Phase 1）**：新增 `memory_candidates`、`deep_memories`（含 `subject_user_id`）、`prospective_notes`、`relation_state`、`memory_tombstones` 五张表（统一 `session_id` 列名，`LATEST_SCHEMA_VERSION = 8`），并幂等为 `summaries` 新增 `covered_start_id` / `covered_end_id` 两列（`/总结` 自动填写，历史行保持 `NULL` 不回填）
- **活体记忆、确定性关系与墓碑防复活仓库（Phase 2）**：新增 `core/memory/living_memory_store.py`（`LivingMemoryRepository`，挂载于 `MemoryStore.living`），强制公域写隔离（`relation_state`/`prospective_notes`/`memory_candidates` 物理拒写公域会话）、小纸条单域 ≤ 5 条与 3–7 天 TTL 钳制、0 LLM 确定性关系更新与 3 天半衰期摩擦衰减、撤回与墓碑单事务原子落盘及查询/候选入队前置防复活过滤
- **结构性单向隐私膜（Phase 3）**：新增 `core/memory/privacy_membrane.py`（`PrivacyMembrane`）并接入 `reply_pipeline.py`，统一按 `ChannelProfile.memory_read_scope` 裁剪上下文读取：`PUBLIC_READONLY` 对所有私域表零查询、零注入，仅保留 `sanitized_source_platform == "public"` 的 `self_timeline` 经历并允许其单向回流私域；新表均为空时提示词与现网字节级一致，绝不触碰固定前缀缓存
- **P1 休眠期分批巩固（Phase 4）**：新增 `core/simulation/sleep_consolidation.py`（0 LLM、显式 `now_ts: int` 满足全部 AST/正则守卫），在 `learning_scheduler.py` 休眠期以每批 20 条的独立小事务执行多证据跨日晋升、`needs_approval` 事务外返回、动态遗忘强化衰减、小纸条过期清理与墓碑联级失效；非公域群聊/私聊有效人类消息接入确定性 `record_relation_interaction`
- **默认关闭的脱敏遥测与数据轨 D2 B 站热评被动采集（Phase 5）**：新增 `core/telemetry.py` 与 4 项热重载开关（`ENABLE_INTERACTION_TELEMETRY=false`、`TELEMETRY_TTL_DAYS=14`、`ENABLE_BILI_HOT_COMMENT_COLLECTION=false`、`BILI_HOT_COMMENT_TTL_DAYS=30`）；遥测仅落盘 9 个脱敏标量字段与首次启用懒生成的本地随机盐 `.salt`；D2 经 `VideoWatcherSkill` → `VideoWatcherReader` 复用已拉取的最多 8 条热评做 0 额外请求脱敏采集，均支持 TTL 清理与写盘失败静默降级
- **归档与离线验收**：`v0.6.4_privacy_memory_plan.md` 已归档至 `docs/archive/`；`python tools/verify_offline.py` 全部通过（全量离线单测 **366 项**通过，全推送区间 Ruff、Ruff Format、Mypy 全绿）

## v0.6.3 | 2026-12-29 | 双尺度状态内核、施密特迟滞与全局注意力（schema v7）
- **schema v7 增量迁移与零跳变回填（Phase 1）**：`global_state` 幂等新增 `mood_fast`、`mood_slow` 与 `activity_mode_since` 三列（`LATEST_SCHEMA_VERSION = 7`），并在同事务对已有 v6 实例无损回填 `mood_slow = mood, mood_fast = 0.0`；既有无关单测同步解除硬编码 schema 版本断言
- **纯计算双尺度情绪方程与施密特迟滞（Phase 2）**：`core/persona/state_math.py` 落地快情绪（$\tau_{\text{fast}}=25\text{ min}$、`[-20, 20]` 钳制）+ 慢心境（$\tau_{\text{slow}}=360\text{ min}$、$\alpha=0.20$、解析均值 $\bar{E}_{\text{fast}}$、回归基线 $M_0=\text{mood\_baseline}+\text{tomorrow\_mood\_bias}$）稳态方程，以及直接驱动中文四档 `activity_mode`（`活跃`/`摸鱼`/`犯困`/`休眠`）的施密特迟滞双阈值与最小休眠时长（30 分钟）
- **单一状态机接入、防覆盖改造与热回退开关（Phase 3）**：新增热重载配置 `STATE_KERNEL_MODE=dual_scale|legacy`（默认 `dual_scale`，保留 `legacy` 观察一个版本至 v0.7.0 清理）；`StateEngine` 接入全局跨会话 5m 快窗（$\le 12$）+ 20m 单群（$\le 10$）/全局（$\le 15$）硬上限与公域阻尼，`mood` 强制作为派生缓存列写入；`lifecycle.py`（3 处）、`reflection.py`（3 处）与 `state.py` 内部元数据写入全面改为窄字段原子 `UPDATE`，彻底杜绝后台覆盖实时水位与 `updated_at`
- **纯内存全局注意力与跨会话调制（Phase 4）**：新增 `core/simulation/attention.py`（`AttentionState`、`reduce_attention_state` 与单 `threading.Lock` 保护、零 `await` 的 `GlobalAttentionTracker`），在 `dual_scale` 下仅对异群非直呼插话施加标量概率/防抖延迟调制，绝不落盘、不泄露其他会话内容、不拦截指令/直呼/主人私聊；新增真实临时 SQLite v7 跨模块串联测试
- **7 日双核对比仿真与离线验收（Phase 5）**：扩展 `tools/simulate_state.py` 支持 `--kernel-mode {dual_scale,legacy}` 与 `--compare-kernels`（`schema_version: 2` 容差门禁与切换次数对比），7 日对比返回退出码 `0` 且 `passed=true`；`v0.6.3_dual_scale_state_plan.md` 已归档至 `docs/archive/`，`python tools/verify_offline.py` 全部通过（全量离线单测 **344 项**通过，全推送区间 Ruff、Ruff Format、Mypy 全绿）

## v0.6.2 | 2026-12-29 | 公域风控内核、schema v6 持久化幂等与公域学习隔离
- **schema v6 持久化底座（Phase 1）**：新增 `scope_runtime_state`（跨重启全局冷却/6h 熔断/本地日历日配额与单线程止损轮次）与 `outbound_intents`（实弹出站 `INSERT OR IGNORE` 幂等预占与重启 `pending -> aborted` 崩溃恢复）；新增 `RuntimeStateRepository` 并支持单 SQLite 事务双行原子写回（`save_risk_states`）
- **纯函数风控内核与引战下限（Phase 2–3）**：新增 `core/simulation/` 核心子包（零 `adapters`/`integrations` 依赖），落地双状态纯函数 `reduce_risk_state`、`RuntimeEventKind`/`RuntimeEvent` 及严格 fail-closed 的 0-Token 确定性 `ProvocationFilter`（配热加载词表 `prompts/lexicon/provocation_rules.txt` 与 `BILI_PROVOCATION_THRESHOLD`）
- **B 站线程键贯通与公域学习彻底隔离（Phase 4）**：B 站入站会话从历史 `bilibili:group:<oid>` 切换为 `bilibili:thread:{public_token}` 并贯通审批队列与线程登记；`message_store.py`、`learning_scheduler.py`、`profile_growth.py` 统一限定仅非公域 `SessionKind.GROUP` 进入夜间反思、兴趣演化、自我知识库与群友档案提炼
- **影子比对、核心接管与出站幂等（Phase 5）**：新增 `RISK_KERNEL_MODE=shadow|active`（默认 `shadow`），接入入站/出站 `provocation` 门禁、启动持久熔断镜像同步与实弹崩溃防重发；`active` 模式由核心 Reducer 决策跨重启硬边界并保留内存细粒度附加护栏，不放宽 `BILI_DRY_RUN=false` 人工审批；`/b站状态`、`/b站只读`、`/b站恢复` 同步对接核心态
- **数据轨 D1 只读盘点工具（Phase 6）**：新增 `tools/ml_data_audit.py`（`mode=ro` + `Connection.backup()` 零写盘、按 `(platform, session_kind, role)` 分离历史公域数据、零正文/昵称/ID 隐私守卫）
- **归档与离线验收**：`v0.6.2_public_risk_kernel_plan.md` 已归档至 `docs/archive/`；`python tools/verify_offline.py` 全部通过（全量离线单测 **318 项**通过，增量与全推送区间 Ruff、Ruff Format、Mypy 全绿）

## v0.6.1 | 2026-12-28 | 地基加固：测试夹具解耦、增量迁移框架、新命名空间与 B 站人工审批
- **测试基线解耦（Phase 0）**：新增中性合成人设测试夹具（`tests/fixtures/personas/synthetic_companion/`）与 `tests/support/` 清理辅助，16 个测试文件彻底脱离生产人设目录；`tools/simulate_state.py` 改按 `ACTIVE_INSTANCE_ID` 或测试夹具解析人设并支持 `--dry-run`
- **v0.6.0 遗留项收口（Phase 1）**：为 B 站非强制自主浏览新增启动宽限期（`BILI_AUTO_BROWSE_STARTUP_GRACE_SECONDS`，默认 1800s，`/b站刷一下` 不受限）；主动求投喂（`hunger_nudge`）取消饭点前置条件、改为仅按饱食度触发并在当日未分享时单独优先送审，保留全部 7 项硬门禁与失败零脏写
- **有序增量迁移框架（Phase 2）**：全量表结构与索引 DDL 收口至 `core/memory/migrations.py`（`LATEST_SCHEMA_VERSION` 保持 5，`database.py` 不再持有 DDL）；支持步骤严格递增校验、独立 `BEGIN IMMEDIATE` 事务提交、已有库升级前自动 `backup()` 至 `backups/`（最多保留 3 份）及高版本库拒绝启动保护
- **命名空间扩展与渠道画像协议（Phase 3–4）**：`core/identifiers.py` 新增 `feed` / `thread` 会话类型与 `SessionKind` 查询，修复三段式拼接幂等问题并同步修订 `AGENTS.md` 契约 3、12；`core/protocol.py` 定义 `InteractionMode`、`MemoryReadScope`、`MemoryWriteScope`、`ChannelProfile` 与纯推导函数 `derive_channel_profile`
- **B 站实弹人工审批（Phase 5）**：新增 `adapters/bilibili/approval_store.py`（原子 JSON 队列，待审上限 20 条，惰性过期 `BILI_APPROVAL_TTL_SECONDS`）；`BILI_DRY_RUN=false` 时线程回复与自主主评论强制入队等待主人审批（`/b站待审`、`/b站通过 <ID>`、`/b站拒绝 <ID>`），审批后在锁内复核熔断与限流且同一 ID 最多发送一次；同步补齐 `PlatformConfig` 快照字段
- **归档与离线验收**：`v0.6.1_foundation_plan.md` 已归档至 `docs/archive/`；`python tools/verify_offline.py` 全部通过（全量离线单测 **289 项**通过，增量 Ruff、Ruff Format 与 Mypy 全绿）

## v0.6.0 | 2026-12-28 | 开源工程护栏、可观测性工具链与双轨模型网关
- **工程护栏与离线 CI**：新增架构依赖、命名、提示词与模型配置守卫，统一 `ruff`、`mypy`、`unittest` 的离线验收口径，并通过 `tools/verify_offline.py` 与 GitHub Actions 工作流执行；补齐 `.editorconfig`、`.gitattributes` 和缓存忽略规则
- **可观测性与自助排错**：新增按 UTC 日期写入的脱敏 `TokenLedger`、`dev_cli.py inspect-prompt` Prompt 透视和 `simulate_state.py` 七日状态机仿真器，复用生产上下文与状态机逻辑
- **双轨模型网关**：抽离供应商无关的 `LLMProvider` 协议与中性 DTO，保持 Gemini 原生通道为默认路径，新增可选的 OpenAI-compatible 通道，统一接入失败静默降级、错误脱敏、Token 账本和幂等关闭
- **离线评测闭环**：新增脱敏 `golden_dataset.json`，`eval_replay.py` 支持 `--dry-run`、受控 `--live` 和本地 `--compare` 报告，公共 CI 严格不调用真实模型
- **兼容项与历史债务收口**：在 `QQ_ADAPTER_IMPL=modular` 实机跑稳后，彻底移除 D-05/06/07（`USE_NATIVE_MULTITURN` / `OWNER_IDS` / `CONTEXT_MODE=legacy_split`）、D-01/02（`napcat_legacy.py` / `napcat.py` / `napcat_parser.py` 及旧导入包装）、D-03（核心层与 `main.py` 统一使用 `ChannelAdapter`）及 D-08/09/10/11（旧 `bvid` 缓存回退、`preset.md` / `legacy_db_path` 兼容、旧 v1 整型 ID 迁移与 v1→v4 历史增量迁移，新库直接初始化完整 `schema v5`）；保留 D-12（CQ 码解析）与 D-13（B 站凭证大小写键兼容）
- **离线验收**：全量离线单测 262 项全部通过；`python tools/verify_offline.py` 下 32 个变更 Python 文件增量 Ruff、Ruff Format 与 Mypy 全部通过

## v0.5.8 | 2026-12-27 | QQ / NapCat 模块化与旧接口清理收尾
- **QQ / NapCat 分层落地**：新增 OneBot v11 协议层、NapCat transport/gateway 与 `QQAdapter`，通过唯一工厂装配，默认保留 `QQ_ADAPTER_IMPL=legacy` 并提供 `rollback_qq_adapter()` 回滚入口；适配器生命周期、断线收敛和幂等关闭均由离线测试覆盖
- **旧接口与重复实现收口**：按五阶段完成已确认死代码、视频链路兼容入口、测试续命接口、重复包装层和 `BotBrain` 残余转发的迁移与清理，统一视频协议、`session_id` 冷却键和公共协作者入口；A-11、D-01～D-13 等仍需迁移或观察周期的兼容边界继续保留
- **审查台账并入计划**：将旧函数审查范围、全文搜索证据、暂缓项目、阶段测试与回滚记录并入 `docs/v0.5.8_qq_napcat_modularization_plan.md` 末尾附录，删除独立的旧函数报告与清理指南文件，保留计划内的 legacy 回滚说明
- **离线验收**：`python -m unittest discover -s tests -v` 共 233 项通过，Ruff 全仓检查通过，Mypy 全仓检查通过，未使用真实 QQ WebSocket、外网或生产凭证

## v0.5.7 | 2026-12-27 | B 站独立性与可靠性收尾
- **公开互动与发评风控收口**：接通自主浏览成功后的 B 站专用评论回调，强制跳过手动触发路径，并保持公开渠道门禁、白名单、演练模式与 412 熔断约束；新增 `BiliSendResult` 结构化发评结果，补齐凭证安全模式、凭证续期通知与线程映射快照回滚接口
- **平台无关视频协议与解耦**：将视频技能协议定义收口到 `src/skills/video_watcher/protocols.py`，技能通过注入的中立来源客户端工作，不再直接导入或实例化 B 站实现；统一日志命名空间至 `muai.bili.*` 并接入既有三分流
- **启动竞态修复与配置模板重整**：修复开机阶段 B 站凭证检查早于 NapCat WebSocket 建连导致主人私聊告警丢失的竞态问题；按 11 个功能模块重整 `.env.example` 分类与中文注释
- **全仓静态检查收口**：补齐 Python 3.13 导入规范、外部消息 ID 与可选 SQLite rowid 的类型边界、图片拼接与 Gemini SDK 调用类型、命令 Mixin 宿主类型声明，保持运行行为不变
- **归档与离线验收**：v0.5.7 计划书已归档至 `docs/archive/`，全量 195 项离线测试、全仓 ruff 和全仓 mypy 全部通过


## v0.5.6 | 2026-12-27 | 工程护栏、身份映射预留与核心渐进拆分
- **工程门禁与测试分层**：固定显式包路径的增量 ruff/mypy 门禁，新增离线验收入口，并将测试按模块职责与主进程生命周期迁移到 `tests/modules/` 和 `tests/main_process/`
- **schema v5 身份映射与文本消息 ID**：新增默认关闭的 `identity_links` repository 和 `Connection.backup()` 迁移回滚链路，统一外部消息 ID 的 `str | int | None` 输入与字符串存储边界，保持平台命名空间隔离
- **核心大文件渐进拆分**：抽离配置值对象、回复上下文、LLM 上下文、状态数学、BotBrain 运行时与私聊分发协作者，保留既有公开导出与兼容入口
- **公共协议契约**：落地 `SessionScope`、`ExecutionResult`、`PublishGate`、`TaskSchedule` 和 `ChannelAdapter`，接入回复发布门禁与主动任务调度，维持 QQ、B 站现有运行行为
- **跨版本交接**：完成 QQ/NapCat 到 v0.5.8、B 站到 v0.5.7 的边界核对，未创建未来平台占位源码，未开启真实公开互动或触碰生产数据
- **离线验收**：模块测试 142 项、主进程测试 22 项、根目录测试 164 项全部通过，Phase 6 收尾时无新增 Python 文件需要增量静态检查

## v0.5.5 | 2026-12-26 | V2 Harness 架构升级：精简人设与 Lorebook、原生多轮、按需记忆召回与运行期加固
- **核心人设瘦身与按需设定库（`personas/mumu/persona.md` + `prompts/lexicon/persona_lore.txt` + `core/content_assets.py`）**：将常驻核心人设精简为纯 Markdown（旧全量版归档为 `persona_full_legacy.md`），将低频背景与梗设定拆入 `persona_lore.txt` 按近期语境动态召回（支持 `PROMPT_PROFILE`、`ENABLE_PERSONA_LORE`、`PERSONA_LORE_MAX_ITEMS`、`PERSONA_LORE_SCAN_MESSAGES`、`PERSONA_LORE_TIME_COOLDOWN_SEC` 热重载），显著压低常驻系统提示词负担并减少跨语境误触发；同步修复 `InstanceManager` 对无 YAML frontmatter 的纯 Markdown `id_snapshot.md` 封存与指纹校验
- **原生 `user/model` 多轮轨迹与纯时间序上下文（`core/reply_pipeline.py` + `core/llm.py` + `core/config.py`）**：新增 `ENABLE_NATIVE_MULTITURN` 与 `CONTEXT_MODE=chronological`（配套 `CONTEXT_WINDOW_SIZE`、`CONTEXT_STALE_MEDIA_HOURS`、跨日 `--- MM-DD ---` 分隔线与 `slim` 精简尾部），保留 `legacy_split` 与开关无损回退；同步精简回复管线、人设状态提示渲染与主人记忆提炼流程，兼容表情包反引号清理并调宽后台结构化 JSON 输出预算
- **按需只读记忆召回工具与隐私边界加固（`actions/memory_recall.py` + `core/brain.py`）**：新增 `recall_member`、`search_memory`、`search_knowledge` 三个零副作用 Function Calling 工具（受 `ENABLE_MEMORY_PULL_TOOLS` 热控制，开启后自动将每轮顶部静态档案推式注入 `INJECT_PROFILES_MODE` 切为 `off`）；会话 ID、平台与私聊身份全部由后端 `ActionContext` 强制注入，公开渠道自动禁用，群聊主人记忆双重过滤 `[仅私聊]`，`self` 检索限定公开事件白名单，并支持全词优先排序与 8s 超时静默降级
- **运行期稳定性加固与离线评测回放工具（`adapters/` + `core/learning_scheduler.py` + `tools/eval_replay.py`）**：强化 NapCat、B 站适配器/协议客户端、视频阅读、学习调度器与 `main.py` 入口的边界容错与失败重试能力；将评测用例迁至 `ChatRobot/tests/eval/eval_cases.json`，新增 `tools/eval_replay.py` 离线回放与体积统计工具
- **协作规范与单测扩充**：同步更新 `AGENTS.md` 与 `AGENTS_PLAN_STANDARD.md` 对齐 V2 Harness 架构契约；新增 `test_memory_recall.py`、`test_llm_tools.py`、`test_reply_pipeline.py`、`test_runtime_hardening.py`、`test_eval_replay.py` 等测试模块，全量离线单测扩充至 153 个用例并全部通过

## v0.5.4 | 2026-12-26 | 灵魂深化
- **「暮暮」新蓝图与全仓品牌统一（`personas/mumu/` + `instances/mumu_main/`）**：新增深度行为化的 `mumu` 人设蓝图（融入乐天精力过剩、顺毛/炸毛反差、小鱼干罐子、AI 姐妹日常与克制诗人底色），默认激活实例切换为 `mumu_main` 并兼容既有 `jiqimao`；同步重写 `catchphrases.txt`、`foods.txt`、`memes.txt` 等热加载词典，新增一键无损重封存工具 `tools/reseal_persona.py`（支持 `--dry-run`、异常自动回滚与 SHA-256 校验，绝不触碰 `memory.db`）
- **表情包情绪分桶与 0 Token 规则触发（`stickers/` + `core/content_assets.py` + `core/reply_pipeline.py`）**：将 71 张平铺图重整为 **14 个日常情绪桶 + 3 个 `_` 前缀规则触发桶**（`_困了晚安` / `_冷热体感` / `_特殊场景`，日常 0 占用 Prompt、命中关键词即刻激活），支持 `low_` 前缀降权抽图（`0.25x`）、动态子集释义渲染、`[sticker:标签]` / `[表情:标签]` 双格式兼容及动作工具编号直达；`/详细状态` 同步展示日常桶与规则桶明细
- **全量 8 份提示词规范化**：`dialogue_cue_template.md` 新增高频网感起手式黑名单（禁「好家伙/这波直接/属实是」等）与无前摇直说规则；`llm_prompts.md` 统一「咱/本喵」人称、优化短句去句号节奏，并将静默识图按「表情包 15~25 字 / 文字截图 40~60 字」弹性分级；`summary_prompt.md` 与 `star_citizen_guide.md` 清除 QQ 裸 Markdown `**`；`proactive_prompt.md` / `reflection_prompt.md` / `drift_check_prompt.md` 对齐防营销号、偶发诗意与起手词复读检查；消除 `prompts/skills/video_watcher.md` 孤儿文件并放宽中长视频客观汇总至 `120~260` 字
- **0 Token 反重复引擎、算力提纯与日志三分流**：`ReplyPipeline` 新增 `extract_reply_opener()`、`build_anti_repetition_hint()` 与 `filter_recent_stickers()`（受 `ENABLE_REPLY_ANTI_REPEAT` / `REPLY_ANTI_REPEAT_WINDOW` 热控制，仅注入动态尾部绝不破坏固定前缀缓存）；`MAX_TONE_CUE_CHARS` 提升至 `45` 字以完整容纳 `mumu` 态势短句；`GeminiLLM.describe_images()` 固定使用 `thinking_level="minimal"` 砍掉静默识图多余思考消耗；`VideoWatcherReader` 长视频字幕（>3500 字）升级为前 1400 + 中 1100 + 尾 1000 均匀抽样、简介放宽至 500 字并热读取 `video_watcher.md`；`main.py` 日志按维度三分流为 `logs/bot.log`（7 天主业务，过滤 httpx/genai INFO 刷屏）、`logs/error.log`（14 天 WARNING+ 告警堆栈）与 `logs/http.log`（3 天底层网络流水），单测环境自动隔离不写生产日志；清理过期 Phase 6 占位测试，全量离线单测 114 个用例全部通过

## v0.5.2 | 2026-12-25 | 核心超大文件瘦身重构（Pure Refactor）与更新日志更名
- **斜杠指令路由拆分（`core/commands/`）**：将原 1,323 行的单文件 `core/commands.py` 无损拆分为 `handler.py`（375 行）、`memory_cmds.py`（305 行）、`admin_cmds.py`（413 行）、`bili_cmds.py`（220 行）与 `__init__.py`（16 行），保持 `from core.commands import ...` 全部既有导出符号 100% 兼容且无循环导入
- **大脑核心瘦身与三大平级协作器（`core/brain.py` 2,484 → 983 行）**：抽出 `LearningScheduler`（`learning_scheduler.py`，466 行）、`TriggerPolicy`（`trigger_policy.py`，561 行）与 `ReplyPipeline`（`reply_pipeline.py`，595 行）；`BotBrain` 继续持有单一事实源运行态并保留既有方法薄转发，实现零双份状态与零单测破坏
- **状态机与对话短句渲染分离（`core/persona/cue_renderer.py`）**：将 `DialogueCueRenderer`、P1–P7 模板池及短句合成纯函数从 `state.py`（1,180 → 987 行）迁出至 `cue_renderer.py`（228 行），并在 `state.py` 与 `core/persona/__init__.py` 保持同一对象重导出
- **兼容性测试、架构地图与日志更名**：新增 `tests/test_refactor_compat.py`（验证全量公开导出兼容与真实 SQLite 跨协作器串联链路，全量离线单测扩充至 107 个用例并全部通过）；同步更新 `AGENTS.md` 目录树；将版本更新日志正式更名为 `docs/UPDATELOG.md` 并同步全仓引用

## v0.5.1 | 2026-12-25 | 分活跃度随机窗口监听、直呼 5 分钟常驻、夜间反思升格主模型与学习来源权重
- **纯本地 0 Token 群聊三态监听窗口（`core/listening_window.py` + `core/brain.py`）**：将 QQ 等多人群组从 7×24 全量常驻被动监听改为 `DORMANT`（静默省电）/ `RANDOM_WINDOW`（随机窥屏 `90~180s`）/ `ACTIVE_DIRECT`（直呼/指令穿透触发 `5 分钟`常驻并支持回复滑动续期）；私聊与 B 站等公开渠道天然跳过，支持 `.env` 热开关 `ENABLE_WINDOWED_LISTENING` 与全参数热重载
- **动态占比反推开窗概率与防刷屏冷却**：按实时精力与社交电量（先结算 `advance_time(..., update_last_active=False)` 避免清晨被昨夜快照误判）平滑计算活力因子 $v$，由目标单群监听时间占比上限 `LISTEN_MAX_DUTY_CYCLE=0.15` 与单群掷骰冷却 `RANDOM_LISTEN_ROLL_COOLDOWN_SECONDS=90` 自动反推开窗概率，避免刷屏触发 100% 开窗
- **静默态环形纯文本微缓存防断层**：`DORMANT` 态仅在内存中保留最近 `15` 条纯文本（不落盘、不识图、不触发动作与学习计数）；被直呼唤醒时按原 `created_at` 顺序仅回填纯文本短期上下文，严禁对旧消息触发静默识图、画像提炼或学习增量
- **可观测性增强**：管理员指令 `/详细状态` 在群聊中新增「本群监听状态」实时展示（`/状态` 保持精简 7 项不变），`/清空上下文` 同步重置本群窗口态
- **夜间反思升格主模型与学习来源权重调整**：新增 `GEMINI_REFLECTION_MODEL`（留空默认回退主模型 `GEMINI_MODEL`，而非 `GEMINI_BG_MODEL`），`generate_structured_json()` 支持 `model_override`，并将日记字数硬上限放宽至 `280` 字、`tomorrow_hook` 放宽至 `60` 字（同步更新 `reflection_prompt.md`）；QQ 群聊兴趣演化按 `QQ_INTEREST_WEIGHT=0.5` 降权，同时将 `watched_video` 客观摘要按 `source_ref_id` 持久化去重、以标准权重 `1.0` 纳入兴趣演化与自我知识库闭环；全量离线单测扩充至 105 个用例并全部通过

## v0.5.0 | 2026-12-25 | 饱食度生理维度、B 站评论区双向交互与视频阅读、指令权限与终端日志升级
- **饱食度生理维度（Track A）**：SQLite 幂等升级至 `schema_version=4`（`global_state` 新增 `satiety` / `last_fed_at` / `last_food` / `satiety_updated_at`）；实现常规/饭点/休眠三段纯本地 0 Token 懒衰减、吃撑拦截（`>=95`）与单群情绪时间窗限幅、极端饥饿/撑到 `<=40` 字态势短句融合（正常区间 0 额外文本且不破坏固定前缀）；新增热加载食物词典 `prompts/lexicon/foods.txt`、普通指令 `/投喂`（`/喂食`/`/feed`）、自然语言投喂工具 `FeedBotAction` 及饭点低频饥饿主动素材
- **B 站评论区双向外设与跨平台视频阅读（Track B 四层解耦）**：
  - Layer 0 (`adapters/common/`)：100% 平台无关的通用凭证存储、多维滑动窗口限流器 + 风控熔断器、跨重启事件防重、回复清洗与休眠静默轮询器；
  - Layer 1 (`integrations/bilibili/`) + `tools/bili_login.py`：Web 二维码扫码登录（方式 A）、WBI 签名（12h 缓存）、`b23.tv` 短链展开、视频元数据/字幕/热评/搜索/@通知/发评协议；
  - Layer 2 (`adapters/bilibili/`)：`BilibiliAdapter` 极薄胶水层（默认 `ENABLE_BILIBILI_ADAPTER=false`、`BILI_COMMENT_MODE=at_only`、`BILI_DRY_RUN=true`、公开渠道自动剥离隐私与禁拆气泡、HTTP 412/风控码 6h 自动熔断并私聊告警主公）；
  - Layer 3 (`skills/video_watcher/` + `actions/bili_search.py`)：两段式「先客观汇总写 `media_cache`、再交 `BotBrain` 主观判断」视频阅读与 Tier 2 可选 `ffmpeg` 关键帧拼图（含多模态图片透传与无 `ffmpeg` 自动降级），并支持低频自主只读刷 B 站（`ENABLE_BILI_AUTO_BROWSE`）与 `watched_video` 硬锁定仅向 QQ 主公私聊分享直链
- **指令权限收紧、动态白名单与 QQ 侧 B 站指令**：将 `/学梗`、`/记住`、`/关系`、`/看档案` 收紧为管理员指令；新增原子写回 `.env` 并即时热重载的 `/加群`、`/删群`、`/加私聊`、`/删私聊`、`/加友军`、`/删友军`、`/看白名单`；新增 QQ 侧专属 B 站指令（普通：`/看视频`、`/搜B站`；管理员：`/B站状态`、`/B站演练模式`、`/B站只读`、`/B站恢复`、`/B站刷一下`、`/加/删演练模式B站视频`、`/加/删B站用户`）
- **终端日志可读性与人设微调**：终端 Handler 切换为精简 `HH:MM:SS` + 兼容 Windows 的 ANSI 分色格式、过滤 `httpx`/`httpx2`/`google_genai.models` 常规 INFO 刷屏（`logs/bot.log` 保持完整格式不变），回复日志附带暗灰模型耗时/思考尾标，启动「上岗啦喵~」置底输出；人设称呼更新为「主公」与自称「咱/本喵」；全量离线单测扩充至 98 个用例并全部通过

## v0.4.3 | 2026-12-25 | 升级 Python 3.13 + Gemini Helium 双档思考、自省真实注入与友军互聊熔断
- 升级运行环境与 SDK 至 **Python 3.13+** 与 **`google-genai>=3.0.0`**，默认模型切换为 **`gemini-helium`** 并全调用点显式配置双档 `thinking_level`（日常闲聊/看图/联网搜索/主动分享路由 `low`，夜间反思/漂移检查/兴趣演化/自我知识库/档案提炼/总结 `medium`），清理废弃的 `thinking_budget` 配置并加设输出 Token 安全底线
- 修复 `REFLECTION_SCHEMA` 与 `INTEREST_RESPONSE_SCHEMA` 整型 `enum` 触发 `google-genai` Pydantic `ValidationError` 的缺陷，新增全仓原生 Schema SDK 校验防回归单测，并消除 E2E 测试对本地挂钟休眠时段的时间依赖
- 新增 0 Token 自省/学习内容真实数据注入与「提问模式」（自动关闭随机彩蛋口癖、先正面准确回答核心问题），同时调低默认口癖概率至 `0.06`；`daily_diary` 严格仅在主人私聊注入，普通群聊仅共享兴趣与学习笔记
- 新增 `BOT_PEER_USERS` 友军机器人互聊轮数熔断器（方案 A：默认最多连续互聊 2 轮、每轮强制间隔 8–15s、超限进入 4 分钟冷却），彻底杜绝多机器人无限互刷；全量测试扩充至 71 个用例

## v0.4.2 | 2026-12-25 | 上线 MUAI 四大长期学习后台循环、/猫薄荷回血指令与纯图稀释过滤
- 正式挂载 MUAI 四大长期学习后台定时循环（brain.py + config.py）：支持兴趣演化与 7 天衰减、每日夜间反思与慢语义校准、7 天周度风格漂移检查、自我知识库自动归档（source_trust="medium"）及定期 zip 快照，全链路支持 .env 热开关与失败保留计数重试
- 新增管理员指令 `/猫薄荷`（别名 `/恢复精力`、`/回血`），支持一键回满精力与社交电量并解除低电量静默休整期
- 优化群友性格与关系成长过滤（profile_growth.py + message_store.py）：无识图描述的纯图片/表情包占位消息不再计入成长阈值或稀释提炼上下文
- 补充学习、记忆与状态恢复说明文档（docs/LEARNING_AND_MEMORY.md），并修正 `/看梗` 与 `/忘梗` 中的词典路径提示；全量测试扩充至 67 个用例并全部通过

## v0.4.1 | 2026-12-24 | 多群防犯困精力优化、通用联网搜索升级与表情包扩充
- 优化全局状态机精力与社交电量机制（core/persona/state.py + brain.py）：群聊路过围观不再扣除精力/社交电量且不打断白天 5 分钟静默回血，新增全局 20 分钟时间窗封顶防止多群叠加抽干精力，并上线低电量 5–15 分钟概率静默休整期（主人私聊与指令不受拦截）
- 将 `/查梗` 升级为通用联网搜索指令 `/搜索`（llm.py 新增 `search_online()`，保留 `/查梗`、`/搜`、`/联网查` 与 `lookup_meme_online()` 向下兼容）
- 扩充本地表情包图库至 71 张（新增 65_遇见讨厌 ~ 71_小小疑问 共 7 张情绪表情包）
- 统一测试类名与模块导入规范，全量测试扩充至 66 个用例并全部通过

## v0.4.0 | 2026-12-24 | MUAI 架构全面升级：生命实例、全局状态机、兴趣演化与主动陪伴
- 落地“蓝图预设（presets/）与生命实例（instances/）分离”机制：支持内存试聊预览、SHA-256 只读封存校验（id_snapshot.md）及 SQLite schema_version v3 幂等迁移，BotBrain 正式切换为 MUAI 唯一运行路径
- 上线全局单一状态机（core/state.py）与纯本地 0 Token 物理启发：内置单群时间窗限幅、跨会话零诱因透传、2 小时半衰期回弹、P1–P7 张力短句合成与动静分离对话模板（固定前缀跨轮字节级一致）
- 上线可培养兴趣与反回音室模块（core/interests.py），动态高分兴趣以 source="interest" 合并入 0 Token 唤醒池且衰减不影响手动固定词
- 上线夜间反思、慢语义校准与独立周度漂移检查（core/reflection.py），零事件当日 0 Token 跳过，严禁触碰私密原话与只读快照
- 上线主动日常分享调度器（core/lifecycle.py）：完整落地 7 项本地硬门禁、防打扰退避、素材去重、Markdown 剥离与异常零脏写保护
- 上线实例自我知识库与 zip 快照回滚（core/knowledge_maintainer.py），遵循 prepare→validate→commit 原子写入与可信度防越权；并预留 Phase 6 视频观察接口契约
- 精简 /状态 面板为 7 项核心指标（版本/模型/当前情绪/本会话记录/累计回复/识图缓存/插话概率），新增管理员指令 /详细状态 并保持群聊隐私隔离

## v0.3.1 | 2026-12-24 | 安全与隐私加固：全平台白名单默认拒绝与主人记忆默认私密
- 修复 brain.py 白名单仅对 QQ 平台生效的缺陷，改为所有平台群聊与私聊默认拒绝（Fail-Closed）
- 加固 owner_memory.py 主人深层记忆隐私策略：缺省默认仅限私聊，且单批私聊出现保密词时整批强制私密

## v0.3.0 | 2026-12-24 | 模块化架构升级、技能系统、命名空间 ID 与 LLM 报错私聊告警
- 将单元测试拆分为 ChatRobot/tests/ 模块化套件（16 个模块 / 39 个用例），同时兼容 unittest、pytest 与原 test_local.py 入口
- 外置 llm.py 猫娘语气与任务提示词至 prompts/llm_prompts.md（热加载），并将星际公民攻略抽离为可插拔 skills/ 技能与 prompts/skills/star_citizen_guide.md
- 拆分 MemoryStore 为 core/memory/ 四大领域子仓库（消息/档案关系/资产缓存/主人记忆），并全链路统一跨平台命名空间字符串 ID（qq:group:* / qq:dm:* / qq:user:*，含旧库自动备份与无损迁移）
- 新增 LLM 报错诊断分类、API Key 强脱敏、logs/llm_errors.log(.jsonl) 归档及主人 QQ 私聊冷却合并告警，并在 /状态 中展示监控摘要
- 将版本更新日志移至仓库根目录 CHANGELOG.md，作为全项目动态版本号唯一真相源

## v0.2.1 | 2026-12-24 | 代码工程规范化与常数文档完善（Python 3.9）
- 拆分 core/brain.py 的 _flush_burst 与群消息触发评估为多个短小单职责子方法
- 补充开源 LICENSE 与面向 Python 3.9 的 pyproject.toml 工程配置
- 为全仓全部模块级常数补全清晰注释说明并规范化 docstring

## v0.2.0 | 2026-12-24 | 重构为大脑(core)+外设(adapters)多平台架构
- 将 LLM、记忆、知识库、注意力、主人记忆与统一大脑 BotBrain 归入 src/core/，全平台共用且零协议依赖
- 新增 src/adapters/ 外设层（PlatformAdapter 基类 + QQ NapCatAdapter），后续接入 B站/微信/Discord/Telegram 只需新增外设文件、大脑完全不动

## v0.1.8 | 2026-12-24 | 修复直呼撞冷却丢消息问题
- 群内 @机器人、叫名字、引用回复或私聊撞上直呼冷却期时，不再丢弃消息，而是顺延剩余冷却时间入队合并回复
- 非直呼随机插话仍严格受分群冷却约束，保持防刷屏节奏

## v0.1.7 | 2026-12-23 | 优化同人追问续聊注意力唤醒
- 记录每群刚回复过的对话对象，对方在 45 秒内未 @ 机器人直接追问时自动高概率接话
- 同步缩短同人追问时的群冷却缩放，并继续保留 [PASS] 与连聊上限防刷屏机制

## v0.1.6 | 2026-12-23 | 版本更新感知工具
- 新增更新日志热读取与意图识别，被问到「最近更新了什么 / 有啥新功能」时能准确说出自己的更新内容
- 新增 0 Token 指令 `暮暮 /更新日志`（查看版本记录）与管理员指令 `暮暮 /记更新`（群内/私聊直接录入新更新）
- 新增命令行工具 `src/changelog_tool.py`，支持 `add` / `list` / `from-git` 快速同步更新记录

## v0.1.5 | 2026-12-23 | 主人全局深层记忆同步
- 支持从主人私聊自动提炼生日、纪念日、偏好与近况，按隐私分级安全同步到各白名单群聊
- 严格保护隐私：标记「私密」或涉及个人隐私的内容绝不外传到群聊；纪念日当天跨群自动高亮提醒
- 新增主人专属指令 `/记主人`、`/看主人记忆`、`/忘主人记忆`、`/同步主人记忆`

## v0.1.4 | 2026-12-23 | 注意力关键词唤醒与人设兴趣词表
- 上线 0 Token 注意力关键词唤醒机制，水词自动抑制，命中兴趣词或顺着机器人话头追问时自动提权接话
- 按「元气/吐槽/吃瓜安慰/美食玄学/星际公民/深夜催睡」重构 6 组人设兴趣词表，热改 `prompts/attention_keywords.txt` 即生效

## v0.1.3 | 2026-12-23 | 应用层五维上下文注意力机制
- 新增时间衰减、线程亲和、话题重叠、信息密度与主人权重五维打分，自动区分「核心焦点」与「群聊氛围背景」
- 按场景动态调节上下文预算，减少多线聊天串台并节省 Token

## v0.1.2 | 2026-12-23 | 拟人交互、自然语言互动工具与防双开保护
- 新增多气泡分段连发、自主潜水 `[PASS]`、纯表情包回复、0 Token `+1` 复读队形与热聊追问极速响应
- 接入 Gemini Function Calling 自然语言互动表情包工具（如点名让暮暮攻击某位群友并附带对应表情包）
- 新增进程单实例文件锁与事件消息去重，彻底杜绝误双开导致的重复回复

## v0.1.1 | 2026-12-23 | 核心能力搭建
- 打通 NapCatQQ (OneBot v11) + Gemini 多模态看图/动图抽帧拼接、64 张情绪表情包、二次元口癖与热梗词典
- 上线严格按群隔离的 SQLite 长期记忆、群友性格/关系自动成长与星际公民本地 RAG 攻略知识库
