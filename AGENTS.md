# AGENTS.md — MUAI 导航地图与开发硬契约

> 所有参与本仓库开发/审查的 Agent 在修改代码前必须先阅读本文档，严格遵守以下分层边界与跨模块契约。

## 0. Agent 工作入口

- 实际 Python 项目根目录是 `ChatRobot/`。除非任务明确涉及仓库级文件，否则命令和检索均在该目录执行。
- 首轮检索默认跳过 `logs/`、`instances/`、`knowledge/`、`runtime/`、`stickers/`、`personas/`。这些目录包含运行数据、静态资源或人设正文，不是代码导航入口。
- 配置键以 `ChatRobot/.env.example` 和 `src/core/config.py` 为唯一事实来源。不要凭记忆新增同义键或修改本地 `ChatRobot/.env`。
- 变更涉及三个以上文件、核心状态机、并发、风控或持久化时，先列出目标、边界、文件清单和验收用例，再落盘。
- 版本计划书只承载阶段性文件清单、协议细节和迁移步骤；本文件只保留跨版本稳定的硬契约。实施时按对应的活跃版本计划逐阶段执行，已完成版本参考 `docs/archive/` 中的归档计划。未来版本排期与 schema 归属以 `docs/ROADMAP.md` 为唯一真相源；独立支线见 `docs/future/<topic>_plan.md`；`docs/archive/superseded/` 中的被替代草案不作为排期依据。

## 1. 目录与四层解耦边界

```text
ChatRobot/
├── personas/              # 纯声明式角色预设蓝图（personas/<name>/persona.md：YAML 旋钮 + 行为习惯 + 可选 P1-P7 覆盖池）
├── instances/<id>/        # 运行期实例数据（只读 id_snapshot.md + memory.db + knowledge/auto_learned/）
├── prompts/               # 通用提示词与词典模板（热加载；严禁硬编码心理学术语、// 注释与手写 JSON 样例）
├── stickers/              # 表情包情绪分桶图库（14 日常桶 + `_` 前缀 0 Token 规则触发桶，支持 `low_` 0.25x 降权）
├── tools/                 # 离线/运维 CLI（bili_login.py / reseal_persona.py / dev_cli.py / ml_data_audit.py / simulate_state.py / eval_replay.py / verify_offline.py / muai_supervisor.py / alpha_panel/）
├── logs/                  # 三分流日志（bot.log 7天主业务 / error.log 14天告警 / http.log 3天网络；单测隔离不落盘）
└── src/
    ├── core/              # 核心大脑与领域层（严禁直接 import integrations/* 或具体平台适配器）
    │   ├── brain.py           # 主装配器与公共入站编排（仅依赖 core/protocol.py 抽象契约）
    │   ├── brain_dispatch.py  # 私聊指令、动作与回复调度分支
    │   ├── brain_runtime.py   # 去重、会话锁、后台任务和主动调度状态
    │   ├── learning_scheduler.py # 长期学习、watched_video 闭环、自主探索与主动陪伴调度器
    │   ├── trigger_policy.py  # 群聊门控、物理信号、触发仲裁与自省/主人记忆上下文拼装
    │   ├── reply_pipeline.py  # 连发聚合、上下文筛选、模型生成与多气泡派发管线
    │   ├── reply_context.py   # 纯历史上下文、多轮内容和回复去重辅助
    │   ├── llm_context.py     # 纯提示词组装、响应提取和格式化辅助
    │   ├── protocol.py        # 跨层协议、会话范围、执行结果、发布门禁与频道适配器契约
    │   ├── config_values.py   # 纯配置值对象与环境变量解析
    │   ├── commands/          # 斜杠指令路由包（handler / memory_cmds / admin_cmds / bili_cmds，公开渠道一律跳过）
    │   ├── config.py          # 热重载配置 + update_env_key() 原子写回
    │   ├── pacing.py          # 纯确定性群聊/私聊插话节奏与延迟计算（0 Token）
    │   ├── listening_window.py# 群聊动态监听窗口（0 Token，仅作用于非公开群聊）
    │   ├── persona/           # MUAI 单一生命体：state.py / state_math.py / cue_renderer.py / interests.py / reflection.py / lifecycle.py
    │   ├── simulation/        # 纯确定性公域风控与仿真内核（reducer.py / provocation.py / attention.py / sleep_consolidation.py，严禁导入 adapters/* 或 integrations/*）
    │   ├── memory/            # SQLite 持久化（instances/<id>/memory.db，含 migrations.py / runtime_state_store.py / living_memory_store.py / privacy_membrane.py）
    │   ├── telemetry.py       # 默认关闭的脱敏运行遥测与数据轨 D2 B 站热评被动采集（TTL 自动清理，失败静默）
    │   └── knowledge/         # 外部领域知识库与自我知识库（两者职责隔离）
    ├── adapters/
    │   ├── common/            # Layer 0：100% 平台无关外设基础设施（凭证/限流/熔断/去重/清洗/轮询）
    │   ├── qq/                # Layer 2：模块化 QQ 适配器与工厂（依赖 QQGateway 协议）
    │   └── bilibili/          # Layer 2：B 站评论区适配器（极薄胶水层，组合 common + integrations/bilibili）
    ├── integrations/          # Layer 1：第三方平台纯协议层（不依赖 core/brain）
    ├── skills/                # Layer 3：跨平台技能（如 video_watcher 及独立领域技能，与角色人设解耦）
    └── actions/               # Layer 3：确定性动作与 Function Calling 工具（feed_bot / bili_search 等）
```

## 2. 跨模块硬契约（防踩坑红线）

1. **防循环导入与层级单向依赖**：`adapters/__init__.py` 必须保持 `__getattr__` 懒加载；`adapters/common/` 严禁出现平台专属字段、错误码或 `core.brain` 导入；`integrations/` 严禁依赖 `core/`。
2. **适配器必须立即注册**：任何新 `PlatformAdapter` 必须在 `__init__` 末尾调用 `brain.register_adapter(self)`，不得等到收到第一条消息才注册。
3. **统一命名空间 ID**（见 `core/identifiers.py`）：
   - 群聊/频道：`{platform}:group:{raw_id}`；私聊：`{platform}:dm:{raw_id}`；用户：`{platform}:user:{raw_id}`。
   - 内容消费：`{platform}:feed:{name}`；公域线程：`{platform}:thread:{opaque_key}`，`name` 与 `opaque_key` 限 `[A-Za-z0-9_-]{1,64}`，`opaque_key` 不得为平台原生 ID 且不含冒号。
4. **预设快照与提示词规范**：
   - 封存后的 `instances/<id>/id_snapshot.md` 为只读 SHA-256 校验快照，任何后台任务（含反思/漂移检查）严禁改写；修订 `personas/<name>/persona.md` 后统一使用 `python tools/reseal_persona.py` 无损重封存；YAML 解析仅允许 `yaml.safe_load()`。
   - 主对话严格执行**动静分离**：固定前缀（`system_instruction`）严禁混入当前时间、实时水位、时间线或反重复提示，以维持前缀缓存命中；动态态势短句（≤45 字，无数字分值与硬禁令）与 0 Token 起手词/句尾避重仅放于尾部。
   - 后台结构化输出统一走原生 Structured Outputs Schema；公共提示词模板与预设正文严禁出现「本我/自我/超我/Id/Ego/Superego」术语、`//` 注释或手写 JSON 样例。
5. **`media_cache` 键名契约**：
   - B 站视频客观摘要键固定为 `video:bili:<bvid>`（`VideoReport.cache_key`）；
   - 时间线 `watched_video` 的 `source_ref_id` 直接存 `report.cache_key`（已含 `video:bili:` 前缀），读取方严禁重复拼接前缀。
6. **公开渠道物理隔离与单向隐私膜（`AdapterCapabilities.is_public_channel=True`）**：
   - `BotBrain` 必须跳过斜杠指令、群聊动作（复读/表情包）、AI 工具与拆气泡；
   - 上下文读取统一经 `core/memory/privacy_membrane.py`（`PrivacyMembrane`）按 `ChannelProfile.memory_read_scope` 裁剪：`PUBLIC_READONLY` 路径对所有私域表（`user_profiles`、`user_relations`、`owner_memories`、`deep_memories`、`prospective_notes`、`relation_state`）执行零查询、零注入，态势短句仅限 `P3 / P5 / P7` 中性池；公域经历回流复用 `self_timeline`（`sanitized_source_platform="public"`）；`relation_state` 仅由纯本地确定性规则更新且物理禁止公域写入；已入 `memory_tombstones` 的内容在查询、候选入队与 P1 休眠巩固中均禁止复活。
   - 通用公开渠道路径始终禁止主动发评。v0.5.7 的 B 站公开互动若启用，只能由 B 站专用适配器触发，并同时满足显式互动模式、视频或用户白名单、线程归属、`BILI_DRY_RUN=false` 的人工审批、核心 `reduce_risk_state` + `scope_runtime_state` 唯一风控决策、细粒度附加护栏和 412 熔断；所有非 dry-run 且缺少 `runtime_state_repo` 的实弹路径统一 fail-closed 拒绝发送。该路径不得调用通用公开渠道的主动发评能力。
   - 运行遥测与数据轨 D2 B 站热评被动采集（`core/telemetry.py`）均默认关闭（0 目录/0 文件创建），开启后仅落盘脱敏特征/加盐哈希或脱敏热评并按 TTL 自动清理，写入失败静默降级且 D2 严禁发起额外网络请求。
7. **全局单一状态机与边界不对称**：
   - `mood`、`mood_fast`、`mood_slow`、`energy`、`social_battery`、`satiety` 与中文四档 `activity_mode`（`activity_mode_since`）统一由 `core/persona/state.py` 的 `StateEngine` 管理（`global_state id=1`，v7 引入、当前 schema v8）；`StateEngine` 唯一使用快慢双尺度情绪稳态方程与施密特迟滞双阈值，`mood` 作为只由 `StateEngine` 写入的派生缓存列。后台元数据更新必须使用窄字段原子更新方法，严禁整行读改写覆盖实时水位或推进 `updated_at`；后台判断精力/休眠前，必须先调用 `state_engine.advance_time(..., update_last_active=False)` 结算自然恢复。
   - 纯内存全局注意力 `core/simulation/attention.py`（`GlobalAttentionTracker`）由单锁保护且临界区内严禁 I/O 或 `await`，仅对非直呼群聊施加标量概率/延迟调制，绝不落盘、不泄露其他会话内容、不拦截指令/直呼/主人私聊。
   - 低 `social_battery` 仅对主人私聊被动回复放宽（P2）；低 `energy`/休眠期（P1）及主动分享路径一律不放宽；显式斜杠指令走确定性路由不受休眠拦截，但群聊 `/状态` 须隐藏 `owner_signal_note` 等私密字段。
   - `owner_signal_note` 仅在主人私聊触发 P6，原文不得注入动态尾部，过期后惰性清除。
8. **视频理解两段式**：
   - 阶段一（`video_watcher/reader.py`）使用**无角色人设的中立提示词**生成客观 `VideoReport` 存入 `media_cache`；阶段二再交 `BotBrain` 主观表达；
   - `watched_video` 主动分享硬锁定仅向主人私聊（当前为 `qq:dm:<OWNER_ID>`）发送「简短推荐语 + 视频直链」。
9. **模型分级与失败静默降级**：
   - 严禁在源码中硬编码具体模型版本号，统一由 `.env` 配置驱动；主对话与夜间反思（`reflection_model`）走 `GEMINI_MODEL`，高频静默识图、群聊兴趣/笔记、视频客观汇总走 `GEMINI_BG_MODEL`。
   - 推理与温度分流：后台静默识图（`describe_images`）固定使用极简思考（`minimal`）；日常聊天优先低推理（`low`）+ 偏高温度；夜间反思与后台归档整理按需使用中等推理（`medium`）+ 低温。
   - 后台 LLM 调用统一接入 `LLMErrorReporter` 静默降级；调用失败严禁脏写业务状态（不推进退避计数、不标记素材已分享、不标记当日反思已完成）。
10. **外部消息 ID边界**：入站、引用、去重和发送接口接受 `str | int | None`，进入存储前统一规范化为字符串；本地 `messages.id` 仍是整数自增主键，不把平台消息 ID当作本地主键。
11. **身份映射默认关闭**：`identity_links` 只能通过独立 repository 访问，默认不参与跨平台记忆合并；不得按相同昵称、裸 ID 或模型推断自动创建或验证映射。SQLite 迁移和备份必须使用 `sqlite3.Connection.backup()`，测试不得写入生产实例数据库。
12. **平台字段隔离**：B 站 `aid`、`cid`、`oid`、`rpid`、`root_rpid`、`parent_rpid` 只能存在于 B 站 integration DTO 或线程存储中；通用视频模型、时间线、消息协议和持久化只使用 `source_platform`、`source_id`、`source_ref_id` 等平台无关字段。公域线程会话只能使用适配器分配的不透明 key（`{platform}:thread:{opaque_key}`）；`bilibili:group:<oid>` 为待迁移的历史格式，v0.6.2 起不再写入。
13. **QQ / OneBot 分层与生命周期**：`integrations/onebot_v11` 和 NapCat transport 不得依赖 `core`；`QQAdapter` 只能通过 `QQGateway` 工作并经由 `adapters/qq/factory.py` 唯一工厂装配。停止接收事件后才能取消 dispatch，API client 与 transport 的关闭收口在 `QQGateway.close()` 内部顺序执行，且所有关闭步骤必须幂等。
14. **核心公共协议收口**。`core/protocol.py` 是 `SessionScope`、`ExecutionResult`、`PublishGate`、`TaskSchedule` 和 `ChannelAdapter` 的唯一公共定义位置。`SessionScope` 提供不可变会话边界快照，`ExecutionResult` 区分完成值与失败信息，`PublishGate` 负责发布与拆泡门禁，`TaskSchedule` 使用单调时钟管理任务间隔，`ChannelAdapter` 作为结构化频道适配器协议。`PlatformAdapter` 继续保留为兼容基类。
15. **双轨模型网关与可观测性边界**：`core/llm_providers/` 只传递供应商无关的 DTO。Gemini、OpenAI-compatible 及第三方 SDK 对象只能留在各自 Provider 实现内，`GeminiLLM` 作为兼容门面统一接入 `LLMProvider`、`LLMErrorReporter` 和 `TokenLedger`。Provider 失败必须返回可判定的失败信息并静默降级，不得脏写业务状态。
   - `LLM_PROVIDER` 由配置驱动，默认使用 `gemini`，`openai_compat` 仅在显式配置时启用。`TokenLedger` 只按 UTC 日期记录脱敏的供应商、任务、模型、Token、耗时和错误类别，受 `ENABLE_TOKEN_LEDGER` 控制，写入失败不得阻断主流程，也不得写入提示词正文、密钥或 Cookie。
   - `tools/dev_cli.py inspect-prompt`、`tools/simulate_state.py` 和 `tools/eval_replay.py` 必须复用生产上下文、状态机和 Provider 函数。`--dry-run` 与公共 CI 保持全离线，`--live` 只能由维护者在受控本地环境显式触发。
16. **本地常驻运维与前端控制层隔离**：`tools/muai_*`（Supervisor/启动器/计划任务/IPC/CLI/MCP 桥接）与独立前端子包 `tools/alpha_panel/`（及未来 `v0.8.0` 的根目录 `Desktop/`）仅限本机 `127.0.0.1` 回环通信并带鉴权/CSRF 校验；严禁被 `src/` 反向导入、严禁直连业务 SQLite、严禁客户端绕过 `tools/muai_config_editor.py` 直接写 `.env`，且关闭面板或薄客户端不得停止后台运行的 Supervisor / MUAI。

## 3. 测试、安全与提交规范

- **运行与测试命令**（在 `ChatRobot/` 目录下）：`python -m unittest discover -s tests -v`（必须 100% 离线，零真实网络/LLM 调用）。
- **统一离线验收入口**：本地与 CI 使用 `python tools/verify_offline.py` 串联标准测试、受控静态检查和离线回放。该入口不得读取真实 API Key、访问外网、连接 WebSocket 或写入生产数据库。
- **测试职责分层**：`tests/modules/` 只放模块、协议、数据和外设测试；`tests/main_process/` 只放 BotBrain 装配、后台任务、适配器生命周期和跨模块隔离测试。两类测试都不得使用真实外网、LLM、WebSocket 或生产数据库。
- **静态检查命令**：普通交付只检查本轮修改的 Python 文件，例如 `python -m ruff check <changed.py ...>` 和 `python -m mypy --explicit-package-bases --follow-imports=skip <changed.py ...>`。`--follow-imports=skip` 用于避免把未修改的传递依赖纳入本轮门禁。全仓 `python -m ruff check src tests tools` 与 `python -m mypy src` 属于专项债务清理，不作为每次改动的阻断门禁。工具未安装时必须在结果中明确标记为未执行，不能把未执行当作通过。
- **数据库与 Windows 兼容**：迁移/备份 SQLite 必须使用 `sqlite3.Connection.backup()`（禁止在可能存在 WAL 时裸拷贝）；测试清理含只读 `id_snapshot.md` 的临时目录前须先恢复写权限。
- **串联测试优先**：跨模块衔接处只 Mock 外部 HTTP 与 Gemini API，内部模块（SQLite / `StateEngine` / `VideoWatcherReader` / `BotBrain`）用真实 `tempfile.TemporaryDirectory` 串联验证。
- **敏感信息零泄漏**：严禁将真实 QQ 号、群号、B 站 UID、API Key、Cookie（`ChatRobot/.env`、`runtime/bili_credentials.json`）写入源码、测试或公开文档。
- **变更边界**：未获用户明确指令前，不修改 `docs/UPDATELOG.md` 版本号、不执行 `git commit/push`、不改写用户本地 `ChatRobot/.env`、不直接修改已封存实例的 `id_snapshot.md`。

## 4. 结构化实现约束

- **单文件体量**：新职责优先拆成纯计算模块和 I/O 模块。已有大文件按渐进方式拆分，不要求一次性重写。新增文件超过约 500 行，必须在任务说明中写出拆分边界和暂不拆分的理由。
- **类型契约**：跨模块返回值优先使用 `dataclass`、`Enum` 和明确类型注解。裸 `dict` 只用于外部 JSON 边界，并在边界处完成校验和归一化。
- **单一事实来源**：配置默认值、工具注册表、上下文拼装和平台 ID 规则只能有一套权威实现。CLI、评测回放和测试辅助代码应调用生产函数，不复制简化版逻辑。
- **模块顶部说明**：核心管线、平台适配器和大型工具文件的顶部 Docstring 用简短文字说明职责、明确不负责的事情和对外入口。改动时保持说明与实际入口同步。
- **失败路径**：后台调用失败必须静默降级并保持业务状态不变。退避、重试、去重、熔断和发送配额必须有独立状态与可测试的边界。

## 5. 交付前检查顺序

1. 先运行受影响的定向测试，确认失败路径和边界条件。
2. 再运行 `python -m unittest discover -s tests -v`。
3. 对本轮修改的 Python 文件运行 ruff 和 mypy，并记录未执行项。全仓静态检查仅在专项债务清理时运行。
4. 检查 `git diff --name-only`，确认没有触及本地配置、生产数据库、人设正文和排除目录。
5. 需要评测回放时使用 `python tools/eval_replay.py --dry-run`，报告必须区分纯文本字符数与整包 JSON 长度，不使用 `chars // 4` 估算 Token。
6. 多文件或核心状态机施工按计划 Phase 逐阶段交付，一次只执行一个 Phase。Agent 开始前提交文件清单、禁止触碰范围、协议和验收命令，完成后提交测试、静态检查和回滚结果；遇到真实凭证、外网、生产数据库或协议签名漂移时必须停在当前 Phase。

## 6. Agent 自主决策与自由度边界

- 计划书与本文件只锁定目标、跨模块契约、配置键、持久化键、兼容入口、禁止触碰范围和验收结果。模块拆分方式、内部类名、局部算法、测试辅助对象和 CLI 参数解析方式，由执行 Agent 在不违反这些契约的前提下自行选择。
- 只有需要保持外部兼容、跨阶段复用或机器门禁识别的名称才写入硬契约。不要为了预留假想需求增加空壳接口、重复抽象或无行为占位文件。
- 阶段审查点用于阻止跨阶段落盘，不要求 Agent 为每个局部实现细节重复请求确认。当前阶段的方案可以自主收敛。若需要改变已写入计划的硬契约，先停在该阶段并报告影响、替代方案和回滚方式。
- 发现更小、更清晰且契约等价的实现时，优先采用小范围方案，并在阶段汇报中说明取舍。不得以“计划未逐字写出”为理由复制生产逻辑或绕过现有公共协议。

## 7. 基线、守卫与离线 CI 规则

- 新增静态守卫前先对当前基线试跑并记录结果。包入口 `__init__.py`、测试支持文件 `conftest.py`、测试包 `__init__.py` 和数据目录不因通用文件名规则被误判。`docs/` 命名守卫只检查计划书文件，不扫描 `UPDATELOG.md`、架构说明和其他稳定文档。
- Prompt 与人设中的 `//` 规则只拦截行首或空白后的注释标记，必须放行 `http://`、`https://` 和普通文本中的斜杠。禁词和 JSON 样例扫描需要有明确的文件范围与可审计白名单，不能用整目录裸正则代替边界定义。
- CI 的“离线”含义是测试、回放和业务代码不访问真实外网、LLM、WebSocket 或生产数据库。安装依赖可以使用包索引。需要真正断网运行时，计划书必须另列依赖缓存或离线镜像方案。
- `python -m unittest discover -s tests -v` 是仓库的标准门禁。pytest 可以作为本地辅助工具，但新增测试必须能被 unittest 发现，不能依赖 pytest 专属 fixture 或只在 pytest 下执行的隐式行为。
- `.editorconfig` 和 `.gitattributes` 的新增不自动触发历史文件换行符重写。整仓 `renormalize` 或纯格式化提交必须单独列为独立阶段，不得混入功能施工。
