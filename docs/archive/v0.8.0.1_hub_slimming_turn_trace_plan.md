# 中枢瘦身与单轮决策追踪支线计划（hub_slimming_turn_trace_plan）

> **执行前必须通读仓库根目录 `AGENTS.md`。**
> - **文档定位**：独立支线计划。排期、schema 归属与冻结决策以 [`docs/ROADMAP.md`](../ROADMAP.md) 为唯一真相源，本支线在其第六章登记。
> - **前置基线**：`v0.8.0` 正式签收后 `main@c1fed4b`，`schema_version = 10`，离线单测 `897` 项（Python）+ `57` 项（Vitest）+ `34` 项（Cargo）。
> - **`fixed_prefix_sha256` 基线**：`662f619605f5819a3dddfd790d00c54e3f1cabc97903779499058b6545a600aa`，取自 `group_normal`、`owner_dm_low_battery`、`public_bili` 三个场景。
> - **施工方式（2027-01-02 维护者拍板为方案 A + Python/Desktop 双端一并瘦身）**：
>   - v0.8.0 实盘观察期内 `main` 冻结，只接受热修。
>   - 本支线在独立 `git worktree`（`.worktrees/hub-slimming`，分支 `refactor/hub-slimming`）上施工，主工作区保持干净、零干扰常驻实例。
>   - 观察期通过后，先 rebase 吸收热修，全量门禁复验，再由维护者批准合并。
>   - **版本号在合并时由维护者指定**；本计划书随版本归档，并产出单文件发布留证。
> - **一句话定位**：把 Python 核心侧（`brain.py`、`reply_pipeline.py`、`config.py`、`living_memory_store.py`、`llm.py`、`content_assets.py`、`learning_scheduler.py`）、桌面桥接（`adapters/desktop/bridge_server.py`）与 `Desktop/` 双端（`panel_view.ts`、`panel_controller.ts`、`pet_view.ts`、`lib.rs`、`window_win.rs`、`bridge_proxy.rs`）从“万能对象 + 大方法 + 旁路传数据”收敛为窄依赖、按职责拆分的插槽化结构，并借每轮暂存对象 `TurnScratch` 顺带交付**只读、默认关闭、零内容**的单轮决策追踪（Turn Trace），在 Desktop 控制中心可视化。

---

## 一、设计原则与边界

### 1.1 做什么

1. **等价重构**（P0–P4、P6A、P7、P8、P8B，以及 P6B 中的 `ws_hub.py` 轻拆）：对外行为、Prompt 字节、配置语义、持久化结构、22 条 Tauri IPC 协议全部不变，只改模块边界和依赖方向。
2. **单轮决策追踪**（P5、P6B）：唯一新增的功能面，遵守第三节的全部契约。
3. **防回潮守卫与拆分边界原则**：Python 与 `Desktop/` 双端行数和函数长度棘轮（只降不升），外加管线不得反向依赖 `BotBrain` 的 AST 守卫。拆分严格按“面向后续演进与 Agent 读改效率”执行：**多正交业务拼盘且后续高频改动的大文件拆开**；**单域强内聚高频状态机/渲染循环/纯规则表（如 `sprite_renderer.ts`、`state.py`、`memory_production.py`）及观察期/别支线模块（`affect_flavors.py`、`adapters/bilibili/adapter.py`）不强行切碎，统一锁棘轮防回潮**。

### 1.2 绝不做什么（Out of Scope）

- 不改 schema，不碰 `core/memory/migrations.py`，不新增任何表或列。
- 不改任何现有配置键的键名、默认值、取值范围和热重载语义。本支线只新增第四节列出的 2 个键。
- 不改 `prompt_templates`、人设和固定前缀的拼装结果；不调整 `affect_flavors.py` 的算法和表格（只允许改导入路径）。
- **不拆 `adapters/bilibili/adapter.py`**：维护者已拍板留给 [B 站视频能力支线](bili_video_capabilities_plan.md)。本支线不碰 `adapters/bilibili/**` 和 `integrations/**`。
- 不改 `CognitionSnapshot` / `ExpressionPlan` 的公开字段，段间暂存一律走私有的 `TurnScratch`。是否把这些数据并入公开 DTO，留到 v0.9.0 冻结契约时再评估。
- 不做 G1/G2/G3。不过 P5 采集的阶段耗时字段可以作为后续按需合入的 G2 的数据来源，本支线不做分位统计，也不设等待预算。
- 不为假想需求写空壳：DMN、见闻口袋、EMA 基线等后续器官**不预留**追踪字段，等它们落地时再按白名单扩展。

### 1.3 四层边界（继续由守卫锁死）

- `core/` 不得导入 `adapters/` 或 `integrations/`。新增的 `core/pipeline/**` 不得导入 `core.brain`，也不得出现 `._brain`。
- `core/desktop_service.py` 只依赖注入进来的窄协作者，禁止持有 `BotBrain`。
- `Desktop/` 只能经 `127.0.0.1` 的 Bearer 桥接读取追踪数据，不得直连 SQLite 或 `.env`。

---

## 二、目标结构与跨模块契约

### 2.1 目标结构（内部文件名可由执行 Agent 自行收敛，契约以本节为准）

```
core/
  brain.py                  # 生命周期与分发骨架（目标 ≤ 900 行）
  wiring.py                 # 组合根：build_brain_components() -> BrainComponents
  desktop_service.py        # DesktopBridgeService：实现 DesktopBridgePorts
  memory/approval_service.py# MemoryApprovalService：唯一的晋升 / 拒绝写入路径
  config.py                 # Settings 外壳 + 少量跨字段钩子
  config_schema.py          # EnvField 声明表（唯一的键 / 默认值 / 范围 / 热重载真相源）
  pipeline/
    orchestrator.py         # ReplyPipeline：flush_burst → 四段串联（目标 ≤ 700 行）
    deps.py                 # PipelineDeps：管线所需的窄依赖
    scratch.py              # TurnScratch：单轮可变暂存（私有）
    turn_trace.py           # TurnTrace DTO + TurnTraceBuilder + TurnTraceRecorder
    perceive.py  plan.py  execute.py  delivery.py
    cognition/              # 从 _evolve_cognition 拆出的上下文收集器，单文件 ≤ 300 行
  memory/living_memory/     # 子仓库；LivingMemoryRepository 保留为门面
  llm.py                    # ModelGateway（原 GeminiLLM）
  llm_tasks/                # 总结 / 画像 / 记忆抽取 / 识图 / 搜索等领域任务
  assets/                   # lore / stickers / catchphrases / memes / foods 独立资产管理器（content_assets.py 留重导出兼容壳）
  scheduler/                # 后台任务执行器（视频学习 / B 站浏览 / 感知维护 / 周期反思等），learning_scheduler.py 仅留节拍编排与 Readiness Gate

adapters/desktop/
  bridge_server.py          # HTTP 路由分发与发现文件生命周期（目标 ≤ 700 行）
  ws_hub.py                 # RFC 6455 WS 协议帧、单调序号广播、64 队列背压与 64 KiB 降级

Desktop/
  src/windows/panel/
    panel_view.ts           # 面板壳与 Tab 路由（目标 ≤ 450 行）
    panel_controller.ts     # PanelController 薄门面与生命周期（目标 ≤ 450 行，对外签名不变）
    panel_types.ts          # PanelState / PanelBanner 等类型与纯工具函数
    actions/                # memory / supervisor / prefs 独立域动作模块
    ui_kit.ts               # 共享 DOM 原语与时间格式化
    tabs/                   # interact / mood / memory / models / runtime / settings 独立 Tab 模块
  src/windows/pet/
    pet_view.ts             # 桌宠主挂载骨架（目标 ≤ 650 行）
    bubble_view.ts          # 头顶打字机气泡控制器
    hud_controls.ts         # 贴边 3 键悬浮控制胶囊与浮标
    pomo_pill.ts            # 桌宠脚底番茄钟倒计时胶囊
  src-tauri/src/
    lib.rs                  # 模块声明与 Tauri run() 入口（目标 ≤ 400 行）
    state.rs                # AppState 与热键/WebView 自愈
    assets.rs               # 资产包加载与 fallback_static manifest
    commands.rs             # 冻结 22 条（P6B 扩至 23 条）Tauri IPC 命令路由
    window_win/             # mod / geometry / drag / stroll / win32
    bridge_proxy/           # mod / discovery / redaction / ws / client
```

`core/reply_pipeline.py`、`core/memory/living_memory_store.py` 和 `core/content_assets.py` 保留为**重导出兼容壳**，同时加守卫：`src/` 里新写的代码不得再从这些旧路径导入。

### 2.2 必须保持兼容的测试接缝

| 接缝 | 现有引用 | 处置 |
| :--- | ---: | :--- |
| `brain._reply_pipeline` / `brain._learning_scheduler` / `brain._trigger_policy` | 49 / 25 / 10 | 属性名保留 |
| `pipeline._perceive_burst` / `_evolve_cognition` / `_plan_expression` / `_execute_expression_plan` | 约 40 | 签名兼容，改成委托新模块的薄方法；新增可选参数 `turn: TurnScratch \| None = None`，传 `None` 时就地新建 |
| `affect_flavors._apply_resolution_signals` | 1 | 不动 |
| `GeminiLLM` | src 19、tests 57、docs 7 | P8 全量迁移到 `ModelGateway`；保留 `GeminiLLM = ModelGateway` 别名到 v0.9.0 冻结时删除，守卫禁止 `src/` 使用旧名 |
| 17 个 RuntimeContext 兼容代理属性（`_last_bili_browse_ts`、`_reply_count` 等） | 约 30 | P1 把测试改成走 `runtime_ctx`，然后删除这些属性 |

### 2.3 `TurnScratch` 契约

- 由 `flush_burst` 每轮创建一个，随本轮结束丢弃；不跨轮、不跨会话、不持久化。
- 承载原先 4 组 `id()` 旁路字典里的全部数据：阶段 deep memories、sticker 向量、affect 快照、联网搜索上下文、`affect_cue_id`。
- 持有本轮的 `TurnTraceBuilder`；追踪关闭时换成空实现，开销为零。
- 删除 `_track_*` / `_consume_*` 共 10 个方法、`_MAX_PENDING_STAGE_TRACKING` 和相关实例字典。

---

## 三、单轮决策追踪（Turn Trace）契约

### 3.1 数据模型（白名单，只允许下列字段）

| 分组 | 字段 |
| :--- | :--- |
| 元信息 | `trace_id`（随机短 ID）、`boot_id`、`seq`（进程内单调）、`started_at`、`session_kind`（`owner_private` / `private` / `group` / `public_feed` / `public_thread` / `desktop`）、`platform`、`scope_ref`（复用 `TelemetryWriter.compute_scope_hash` 的加盐哈希，**禁止原始会话 ID**） |
| 触发 | `is_direct`、`is_followup`、`burst_count`、`has_images`、`trigger_kind`（枚举） |
| 阶段耗时 | `perceive_ms`、`cognition_ms`、`plan_ms`、`model_ms`、`delivery_ms`、`total_ms` |
| 认知来源 | 按来源（`lore` / `memes` / `timeline` / `changelog` / `deep_memories` / `self_knowledge` / `owner_memory` / `skill` / `web_search` / `stickers`）各记 `injected: bool`、`count`、`chars`；deep memories 额外记 `ids`（整数主键）；`dedup_removed`；`skill_name`；`web_search_reason`（枚举） |
| 情绪与状态 | Top-2 情绪味道的 `label` 和 `intensity`、`affect_cue_id`、`activity_mode`、`mood_fast`、`mood_slow`、`energy` |
| 表达规划 | `thinking_level`、`max_bubbles`、`length_budget`、`allow_pass`、`dynamic_tail_chars`、`within_cap`、`fixed_prefix_sha12`（前 12 位，用于逐轮核验前缀漂移） |
| 执行与出站 | `provider_slot`、`route_name`、`fallback_used`、`tokens_in`、`tokens_out`、`tool_calls`（工具名 + `ExecutionGuard` 裁决枚举）、`structured_failure`（枚举）、`send_outcome`（`SENT` / `FAILED` / `UNCONFIRMED` / `PASS` / `SKIPPED`）、`bubbles`、`sticker_sent` |
| 隐私 | `is_public_channel`、`privacy_check_ok`、`gate2_stripped`（计数） |

### 3.2 硬契约

1. **零内容**：不记用户消息、回复、Prompt、记忆、设定或搜索结果的任何正文，也不记 QQ 号、群号、UID、Cookie、API Key、宿主绝对路径。字段只能是枚举、计数、数值、整数主键或哈希。
   - 是否为主人私聊的 deep memories 附带 ≤24 字标题预览，属于 **P5 停顿审查点**，默认不附带。
2. **只写不读**：管线和任何认知器官都不得读取 `TurnTraceRecorder` 里的数据，追踪结果不能成为回复策略的隐式输入（与运行时治理支线第二节一致）。由 AST 守卫保证：只有 `desktop_service.py` 可以调用读取接口。
3. **零副作用**：不调用 LLM，不访问 SQLite，不写盘，不改固定前缀；只存在内存环形缓冲里，重启即清空。
4. **失败静默**：构建或记录时出现任何异常，只打 `debug` 日志并丢弃本条追踪，绝不影响回复、发送和落库。
5. **公域同等适用**：公域和群聊的轮次也记结构化追踪，但追踪构建器不得为此查询任何私域表。
6. **全出口覆盖**：成功、选择沉默（pass）、结构化失败、模型失败、门禁拒绝、发送失败，每个出口都要产出恰好一条追踪，不能漏记，也不能重复。

### 3.3 暴露路径

- **核心端口**：`DesktopStatePort` 新增 `get_desktop_turn_traces(limit: int) -> Sequence[Mapping[str, Any]]`，按时间倒序返回，`limit` 钳制在 `[1, TURN_TRACE_MAX_ITEMS]`。
- **桥接**：新增端点 `GET /api/v1/trace/recent?limit=N`，必须带 Bearer 请求头鉴权，Token 禁止放在 query 里。新增 WS 事件 `turn_traced`，只推 `trace_id`、`session_kind`、`send_outcome`、`total_ms` 这几个摘要字段，受现有 `64 KiB` 单帧上限和背压约束。追踪关闭时，端点返回 `{"enabled": false, "items": []}`。
- **Desktop**：Rust 侧新增 `bridge_get_turn_traces` IPC 命令；TS 侧新建独立视图模块（**禁止继续加长 `panel_view.ts`**），挂在「⑤ 运行」页下作为“决策追踪”子区：列表加详情展开，纯只读。

---

## 四、配置项与热重载

| 变量名 | 默认值 | 取值范围 | 热重载 | 说明 |
| :--- | :--- | :--- | :---: | :--- |
| `ENABLE_TURN_TRACE` | `false` | bool | ✅ | 单轮决策追踪总开关；关闭时用空实现，开销为零 |
| `TURN_TRACE_MAX_ITEMS` | `50` | `10–200` | ✅ | 内存环形缓冲容量；热重载时按新容量截断 |

两个键都要同步进 `ChatRobot/.env.example`、`config_schema.py` 和 `docs/ARCHITECTURE_AND_FEATURES.md`。本地 `ChatRobot/.env` 不动。

---

## 五、分步施工清单

**全局禁止触碰**（所有 Phase 都适用）：
`core/memory/migrations.py`、`ChatRobot/.env`、`instances/**`、`id_snapshot.md`、`docs/UPDATELOG.md`、`prompt_templates` 与人设资源、`adapters/bilibili/**`、`integrations/**`、`core/persona/affect_flavors.py` 的逻辑。

**全局纪律**：
- 共享枢纽（`brain.py`、`reply_pipeline.py`、`config.py`、`llm.py`、`wiring.py`）必须串行修改。
- 每个 Phase 验收通过后执行 `git commit --only <本 Phase 写域>`，**严禁 `git push`**。
- 每个 Phase 调试期可先跑 `python tools/verify_offline.py --base main --lint-only`（秒级全支线 `ruff` / `format` / `mypy`）与定向单测；提交前必须过 `python tools/verify_offline.py --base main`，并确认三场景 `inspect-prompt` 的 `fixed_prefix_sha256` 与基线**字节级一致**。

### P0　基线与防回潮护栏（零 `src/` 改动）

- **前置依赖**：在 `main@c1fed4b` 上建 worktree `.worktrees/hub-slimming` 和分支 `refactor/hub-slimming`。
- **`write_scopes`**：`ChatRobot/tests/modules/test_module_size_budget.py`（新建）、本计划书。
- **核心动作**：
  - 行数棘轮：覆盖 `ChatRobot/src/` 全部超 800 行文件及 `Desktop/` 全部超 800 行 `.ts`/`.rs` 文件（含 `panel_view.ts`、`panel_controller.ts`、`pet_view.ts`、`sprite_renderer.ts`、`manifest.ts`、`lib.rs`、`window_win.rs`、`bridge_proxy.rs`），以当前实测行数为上限。
  - `ChatRobot/src/` 与 `Desktop/src` / `Desktop/src-tauri/src` 下新建代码文件不超过 800 行；`ChatRobot/src/` 新写的函数不超过 150 行；现存超标文件与函数列入豁免名单，名单只减不增。
- **验收**：双端基线守卫通过；记录基线单测数（897 py / 57 vitest / 34 cargo）和三场景前缀 sha。

### P1　`brain.py` 拆出 Desktop 服务与记忆审批服务（等价）

- **`write_scopes`**：`core/brain.py`、`core/desktop_service.py`、`core/memory/approval_service.py`、对应测试、棘轮数值。
- **`forbidden_scopes`**：`core/protocol.py`（端口协议不变）、`adapters/desktop/**`。
- **核心动作**：
  - `DesktopBridgePorts` 的全部实现迁到 `DesktopBridgeService`。
  - 晋升 / 拒绝迁到 `MemoryApprovalService`，成为唯一写入路径，`/记忆` 指令和 Desktop 共用。
  - 退役 17 个兼容代理属性，同步迁移测试。
- **验收**：Desktop 桥接与记忆审批测试、`tools/muai_alpha_drill.py` 5/5 全绿；墓碑防复活测试全绿；`brain.py` 行数下降 ≥ 800。

### P2　`config.py` 改为声明式表驱动（等价）

- **`write_scopes`**：`core/config.py`、`core/config_schema.py`、`tests/modules/test_config_schema_equivalence.py`（新建）。
- **核心动作**：
  1. **先**写黄金等价测试：覆盖默认值、边界值、非法值、热重载前后、Desktop 非回环地址 fail-fast、故障转移跨字段校验等夹具，断言新旧实现的 `dataclasses.asdict(settings)` 逐字段一致。
  2. 再把 `reload_if_changed` 改成表驱动循环加钩子，删除旧代码。
  3. 加一条守卫：`.env.example` 和 `config_schema.py` 的键集合必须双向一致。
- **验收**：等价测试全绿后才能删旧实现；`config.py` 行数 ≤ 1100。

### P3　`TurnScratch` 替换旁路字典（等价）

- **`write_scopes`**：`core/reply_pipeline.py`、`core/pipeline/scratch.py`、对应测试。
- **核心动作**：按 2.3 节落地，删除 10 个 `_track_*` / `_consume_*` 方法和相关实例字典。
- **验收**：回复链路单测、公域零注入测试、deep memory 召回计数测试全绿；前缀 sha 零漂移。

### P4　管线阶段模块化 + `PipelineDeps` + 组合根归位（等价）

- **`write_scopes`**：`core/reply_pipeline.py`（改成兼容壳）、`core/pipeline/**`、`core/wiring.py`、`core/brain.py`、对应测试。
- **核心动作**：
  - 按 2.1 节拆出各阶段；把 `_evolve_cognition` 拆成若干收集器。
  - 14 个被白盒调用的 brain 私有方法，要么下沉到管线或对应领域，要么升级为 `PipelineDeps` 上的公开窄方法。
  - 约 35 个组件的构造迁到 `wiring.build_brain_components()`，`BotBrain.__init__` ≤ 80 行。
  - 打开 AST 守卫：`core/pipeline/**` 不得出现 `core.brain` 或 `._brain`。
- **验收**：全量单测、演练 5/5 全绿；三场景 `inspect-prompt` 的所有字段（`dynamic_tail_chars`、`thinking_level`、`privacy_check` 等）与基线一致。
- **停顿审查点**：本支线改动最大的一步，完成后提交独立只读审查，结论为 APPROVED 才能进入 P5。

### P5　单轮决策追踪：核心侧（新增功能）

- **`write_scopes`**：`core/pipeline/turn_trace.py`、`core/pipeline/**`（埋点）、`core/config_schema.py`、`ChatRobot/.env.example`、`core/desktop_service.py`、`core/protocol.py`（仅新增 `get_desktop_turn_traces`）、对应测试。
- **核心动作**：按第三节实现 DTO、构建器（含空实现）和环形记录器；在每个出口埋点；接入 2 个配置键。
- **验收**：
  - 零内容脱敏测试：用带哨兵字符串的消息、记忆和回复驱动一轮，断言追踪序列化结果里不出现任何哨兵。
  - 全出口各一条测试；异常注入后回复不受影响；关闭时零分配。
  - 只写不读的 AST 守卫；前缀 sha 零漂移。
- **停顿审查点**：维护者确认字段白名单，以及是否为主人私聊附带 deep memory 标题预览。

### P6A　`Desktop/` 前端与 Rust 等价解耦瘦身（等价，先于 P6B）

- **`write_scopes`**：`Desktop/src/windows/panel/**`、`Desktop/src/windows/pet/**`、`Desktop/src-tauri/src/**`、对应测试与棘轮数值。
- **核心动作**：
  - TS 面板侧：`panel_view.ts` 拆出 `ui_kit.ts` 与 `tabs/{interact,mood,memory,models,runtime,settings}_tab.ts`；`panel_controller.ts` 拆出 `panel_types.ts` 与 `actions/{memory,supervisor,prefs}_actions.ts`；保持 `mountPanelWindow`、`PanelController` 导出签名、DOM 结构与样式类名完全兼容。
  - TS 桌宠侧：`pet_view.ts` 拆出 `bubble_view.ts`、`hud_controls.ts`、`pomo_pill.ts`，保留 `mountPetWindow` 契约与热区/打字机/番茄钟行为不变。
  - Rust 原生壳：`lib.rs` 拆出 `state.rs`、`assets.rs`、`commands.rs`；`window_win.rs` 拆为 `window_win/{mod,geometry,drag,stroll,win32}.rs`；`bridge_proxy.rs` 拆为 `bridge_proxy/{mod,discovery,redaction,ws,client}.rs`；全部对外 `pub` 符号经 `mod.rs` / `lib.rs` 保持兼容，22 条 IPC 命令名与返回结构零变更。
- **验收**：`npm.cmd --prefix Desktop run check`（`tsc` + Vitest 57/57 + `vite build`）、`cargo test --offline`（34/34）、Python `test_architecture_contracts.py` 与收紧后的 `test_module_size_budget.py` 全绿。

### P6B　单轮决策追踪：桥接与 Desktop 可视化（新增功能 + `ws_hub.py` 轻拆）

- **`write_scopes`**：`adapters/desktop/**`（端点、WS 事件及顺手从 `bridge_server.py` 抽出的 `ws_hub.py`）、`Desktop/src-tauri/src/**`（IPC 命令）、`Desktop/src/**`（新建独立 `trace_panel.ts` 视图模块、IPC 封装、挂载到 `tabs/runtime_tab.ts` 与 `panel_controller.ts` 动作模块）、对应 Python / vitest / cargo 测试。
- **核心动作**：
  - 顺手将 `adapters/desktop/bridge_server.py` 中的 RFC 6455 WS 帧编解码、单调序号广播、64 队列背压与 `64 KiB` 单帧降级抽为 `adapters/desktop/ws_hub.py`，使 `bridge_server.py` 聚焦 HTTP 路由与发现文件生命周期（目标 ≤ 700 行）。
  - 按 3.3 节实现追踪端点与 WS 事件，直接复用 P6A 拆好的 `commands.rs`、`bridge_proxy/`、`tabs/runtime_tab.ts` 与 `panel_controller` 动作结构。
- **验收**：
  - Python：端点鉴权（缺少或错误的 Bearer 拒绝、query 里带 Token 拒绝）、关闭时的响应、WS 摘要字段白名单、单帧上限。
  - Desktop：`npm.cmd --prefix Desktop run check`、`cargo test --offline` 全绿；`panel_view.ts` 与所有模块均不突破棘轮上限。
  - 真机（在 worktree 产物上做，不影响观察期主干）：开启追踪后，私聊和群聊各一轮都能在「运行」页看到对应条目。

### P7　`living_memory_store.py` 子仓库拆分（等价）

- **`write_scopes`**：`core/memory/living_memory_store.py`（改成门面兼容壳）、`core/memory/living_memory/**`、`core/memory/approval_service.py`（仅改导入）、对应测试。
- **核心动作**：拆成 `CandidateRepo`、`DeepMemoryRepo`、`ProspectiveNoteRepo`、`RelationRepo`、`TombstoneRepo`，共享事务上下文；级联撤销留在门面里协调。
- **验收**：P1-5 并发巩固测试、墓碑传播测试、`relation_state` 公域物理禁写测试、真实临时 SQLite 串联用例全绿；schema 仍为 v10。

### P8　`llm.py` 领域任务外移 + 改名 `ModelGateway`（等价）

- **`write_scopes`**：`core/llm.py`、`core/llm_tasks/**`、`src/` 和 `tools/` 里引用 `GeminiLLM` 的文件、对应测试、引用该名字的文档。
- **核心动作**：
  - 把总结、画像与关系、主人记忆抽取、识图、联网搜索及配套的格式化 / 校验函数迁到 `llm_tasks/`。
  - `chat_reply_with_tools` 拆成请求组装、工具循环、结果解析三段。
  - 类名改为 `ModelGateway`，保留 `GeminiLLM` 别名。
- **验收**：Provider 路由、故障转移、预算 claim、结构化输出失败零脏写等测试全绿；守卫确认 `src/` 里没有 `GeminiLLM` 引用；`llm.py` ≤ 1000 行。

### P8B　`content_assets.py` 与 `learning_scheduler.py` 按域拆分（等价）

- **`write_scopes`**：`core/content_assets.py`（改成重导出兼容壳）、`core/assets/**`、`core/learning_scheduler.py`、`core/scheduler/**`、对应导入迁移与测试、棘轮数值。
- **核心动作**：
  - `content_assets.py` 拆分为 `core/assets/{lore,stickers,catchphrases,memes,foods}.py`，原模块保留重导出兼容壳，并在守卫中禁止 `src/` 新代码从 `core.content_assets` 导入。
  - `learning_scheduler.py` 将视频学习、B 站自主浏览、本地感知维护、周期反思/巩固等后台任务执行器拆入 `core/scheduler/`，`LearningScheduler` 保留节拍编排、2 态 Readiness Gate、跨重启恢复与既有公开/测试方法签名（目标 ≤ 600 行）。
- **验收**：表情包/OCR 侧车缓存、Lore/Meme/Food 词库、休眠唤醒与 2 态 Readiness Gate、B 站自主浏览与 `verify_offline.py` 全绿；三场景前缀 sha 零漂移；棘轮同步收紧。

### P9　合并前收口

- **核心动作**：
  - rebase 到观察期结束时的 `main`，吸收热修。
  - 全量门禁：`verify_offline.py --base origin/main`、`mypy src`、`git diff --check`、Desktop 双端检查。
  - 同步 `docs/ARCHITECTURE_AND_FEATURES.md`（模块与主线程关系）和 `README` 里的目录骨架。
  - 起草单文件发布留证。版本号由维护者指定后，再更新 `UPDATELOG.md`、归档本计划书、ROADMAP 翻绿。
- **停顿审查点**：维护者批准合并。

---

## 六、分层验收与回滚

- **分层顺序**：定向单测 + 增量 `ruff` / `mypy` → 真实临时 SQLite 串联（P1、P7）→ `verify_offline.py` → 封板前 `--base origin/main`、`mypy src`、`git diff --check`。
- **测试纪律**：测试按模块职责命名（不建 `test_phaseX_*`）；等价重构阶段**不得删改既有断言**，只允许迁移导入路径和测试接缝。删掉的旧符号，要先在 `src/`、`tests/`、`tools/` 和文档里全仓搜索确认没有引用。
- **出现以下任一情况，立即回退到上一个 Phase 的提交**，并保留脱敏失败样本：
  - 三场景前缀 sha 或 `inspect-prompt` 任一字段漂移；
  - 公域出现私域上下文、工具或拆泡能力；
  - 失败路径推进了记忆、情绪、分享或冷却水位；
  - 墓碑内容复活；
  - 追踪里出现任何正文或身份信息。
- 主干在观察期内保持不受影响：worktree 分支合并前，`main` 上的运行实例不加载任何本支线代码。
