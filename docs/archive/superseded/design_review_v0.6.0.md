> **[SUPERSEDED]** 已合并入 `docs/ROADMAP.md`，仅作历史参考；文中旧路径与排期不再有效，以 ROADMAP 为准。当前唯一路线图：[ROADMAP.md](../../ROADMAP.md)。

# 评审报告：MUAI 跨平台单一生命体神经仿真与记忆架构设计书

审查对象：[muai-跨平台单一生命体神经仿真与记忆架构设计书.md](file:///C:/Users/29916/Desktop/code/GeminiChatRobot/docs/future/muai-跨平台单一生命体神经仿真与记忆架构设计书.md)
审查方式：每条结论都对照当前 `ChatRobot/src` 代码核实过。本轮没有修改仓库里的任何文件。
基线版本：**v0.6.0**（2026-12-28，见 `docs/UPDATELOG.md`）。设计书的 v0.6.1 → v0.6.2 → v0.6.3 → v0.7.0 排期和这个基线是衔接的。

---

## 一、核实过的代码现状（后续结论的依据）

| 计划中的假设 | 真实代码 | 结论 |
| :--- | :--- | :--- |
| 「兼容 schema v5」，各 Phase 逐步「迁移」新表 | [migrations.py](file:///C:/Users/29916/Desktop/code/GeminiChatRobot/ChatRobot/src/core/memory/migrations.py#L146-L167) 只能**全新建库到 v5**；遇到 v1–v4 直接 raise；遇到 v5 原样返回。**没有增量迁移框架** | 有出入 |
| `summaries` 表「扩展」字段 | `summaries` 不在 migrations 里，在 [database.py](file:///C:/Users/29916/Desktop/code/GeminiChatRobot/ChatRobot/src/core/memory/database.py#L63-L70) 的 `_CORE_SCHEMA_SQL` 中用 `CREATE IF NOT EXISTS` 建立，列名是 `session_id`，没有 `scope_id` | 有出入 |
| scope_id 写成 `bili:feed`、`bili:comment:<oid>`、`wx:moments` | [identifiers.py](file:///C:/Users/29916/Desktop/code/GeminiChatRobot/ChatRobot/src/core/identifiers.py#L69-L101) 的 `normalize_session_id` 会把 `bili:comment:123` 改写成 `bili:group:123`，把 `bili:feed` 改写成 `bili:group:feed`。B 站现有会话 ID 是 `bilibili:group:<oid>`（[adapter.py](file:///C:/Users/29916/Desktop/code/GeminiChatRobot/ChatRobot/src/adapters/bilibili/adapter.py#L394-L404)），平台名是 `bilibili`，不是 `bili` | **冲突** |
| Phase 4 要「接入」dry-run、白名单、线程归属、单楼止损、风控 | 已经存在：`BILI_DRY_RUN`、`BILI_ALLOWED_*`、`BiliThreadStore`（JSON 文件）、`SlidingWindowRateLimiter(per_thread_max_total=BILI_THREAD_MAX_REPLIES)`、`CircuitBreaker` 6h 熔断（[adapter.py](file:///C:/Users/29916/Desktop/code/GeminiChatRobot/ChatRobot/src/adapters/bilibili/adapter.py#L131-L152)）。**「人工审批」在全仓没有任何实现**（搜索 `approv`/`审批` 零结果） | 大部分已经存在；真正缺的审批没有被识别出来 |
| 监听区域 `DORMANT / RANDOM_WINDOW / ACTIVE_DIRECT` 是新设计 | [listening_window.py](file:///C:/Users/29916/Desktop/code/GeminiChatRobot/ChatRobot/src/core/listening_window.py#L1-L28) 已经实现，并且明确规定「不落盘」 | 重复 |
| 资源区域 `ENERGETIC/TIRED/RESTING` + 迟滞 | 现有 `activity_mode` 用的是 活跃/摸鱼/犯困/休眠，阈值是 20/35/55（[state_math.py](file:///C:/Users/29916/Desktop/code/GeminiChatRobot/ChatRobot/src/core/persona/state_math.py#L98-L110)）。有 5 个以上消费方按中文字符串判断：`lifecycle.py:141`、`learning_scheduler.py:432`、`listening_window.py:127/196`、`reply_pipeline.py:604`、`state.py:594/704` | 会出现两套资源态 |
| 「旧 `mood` 由快慢情绪派生，严禁双写」 | `mood` 有 9 处以上写入方：`advance_time`、`observe_signal`、`feed`、`boost_with_catnip`、`apply_reflection_calibration`（经 `tomorrow_mood_bias`），还有 `lifecycle.py` ×3、`reflection.py` ×3 的整行 `save_state` 读改写 | 计划没有列出这些调用方 |
| 新增 `relation_state`、`public_experience_log` | 已有 `user_profiles`、`user_relations`、`owner_memories`；`self_timeline` 已经承载 `watched_video` 等脱敏经历（含 `sanitized_source_platform`），并单向供私域使用 | 部分重复 |
| `ContextAttentionEngine`、`pacing.py` 作为门面 | 两者都存在（`core/context_attention.py`、`core/pacing.py`） | 一致 |
| `numpy` 必选，`runtime/` 不入 Git | `requirements.txt`/`pyproject.toml` 已包含 numpy；`.gitignore` 已忽略 `runtime/`；没有 `neural` 可选依赖组 | 基本一致 |

---

## 二、P0（阻塞项）

### P0-1　scope_id 规范与现有命名空间冲突，会让数据被静默改写
- **【位置/涉及模块】** 设计书 §3.3/§3.4；`core/identifiers.py`、`adapters/bilibili/adapter.py`、`platform_constants.py`
- **【具体问题】**
  1. `bili:comment:<oid>`、`bili:feed`、`wx:moments` 都不符合 AGENTS 硬契约 3（`{platform}:group|dm:{raw}`）。任何一条路径只要经过 `normalize_session_id`/`make_session_id`，就会被改写成 `bili:group:<oid>` 或 `bili:group:feed`，同一会话会被写进两个键下。
  2. 平台前缀写的是 `bili`，但 `BILI_PLATFORM_NAME="bilibili"`，现有 messages 表历史都在 `bilibili:group:<oid>` 下。按计划实施后，同一个评论区会分裂成两个命名空间。
  3. 把 `oid` 编进 scope_id，再写进核心表（`scope_simulation_state`、`public_experience_log`），违反硬契约 12（`oid/rpid` 只能出现在 B 站 DTO 或线程存储里）。
- **【修改建议】** Phase 0 必须先定下 scope_id 和 `identifiers.py` 的对齐方案。有两个选项：(a) 公域评论沿用 `bilibili:group:<opaque>`，用不透明线程 token 代替 oid；(b) 正式扩展 `identifiers.py`，增加 `feed`/`thread` 等类型，并同步修改 `normalize_session_id`、`is_private_session_id`、`extract_raw_id` 以及对应单测。无论选哪个，都要先修订 AGENTS 契约 3，再写代码。

### P0-2　迁移框架不存在，各 Phase 的 schema 版本归属也自相矛盾
- **【位置/涉及模块】** §7.1、Phase 2/3/4/8、§8.2「秒级回滚」；`core/memory/migrations.py`、`database.py`
- **【具体问题】**
  0. 版本背景：v0.6.0 的 D-08/09/10/11 收口**有意删除了 v1→v4 增量迁移链**，新库直接初始化成完整 v5。所以 v0.6.1 面对的是一个「只会建库、不会升级」的迁移器，任何新表都必须先把增量迁移机制建回来。
  1. `apply_migrations` 在全新建库时直接写入 v5 就 `return`，对已有 v5 库什么都不做。也就是说根本不存在「v5→v6」的执行路径。Phase 2 的「迁移底座」实际是**从零重写迁移器**，计划却把它当成一句话带过。
  2. 版本归属互相打架：Phase 2 说「只迁移 `scope_simulation_state`」；Phase 4 要求「建立 `public_experience_log` 最小记录」；Phase 8 又说「统一迁移……`public_experience_log`」。同一张表到底在哪个 Phase、哪个 schema 版本创建，没有定论。
  3. `summaries` 扩展需要 `ALTER TABLE`，`global_state` 要增加快/慢情绪列（见 P0-4），计划都没写；而且 `summaries` 位于 `_CORE_SCHEMA_SQL`，不在迁移链里。
  4. 回滚只写了「从备份恢复」。没有说明 schema 已经升级、新数据也已写入后，回滚旧代码会丢掉哪些数据；也没有降级脚本或「旧代码读新库」的兼容声明。
- **【修改建议】** 增加一份「schema 版本表」：`v6=Phase2（scope_simulation_state）`、`v7=Phase4（public_experience_log 最小列）`、`v8=Phase8（其余记忆表 + summaries ALTER）`。每个版本写成一个幂等函数；全新建库要依次跑完全部步骤；升级前自动执行 `backup()`；每一版都要配「v5 真实结构样本库 → 升级 → 回读」测试。回滚策略要写明「升级后禁止降级运行」，或者列出新列和新表对旧代码的兼容方式。

### P0-3　公域安全闸门在降级时默认放行（fail-open）
- **【位置/涉及模块】** §4.2 MLP-A「provocation 一票否决」、§4.3「失败降级 legacy」、Phase 5/7
- **【具体问题】** 公域发评的引战拦截完全依赖 MLP-A 的 `provocation`。但计划规定，模型缺失、损坏、超时（200ms）或输出 NaN 时，「无缝切回 legacy」；而 `LegacyAffectScorer` 的 `provocation` 怎么算，计划一个字都没写。按常见实现会返回 0.0，结果是**模型一出故障，安全闸门就自动失效**。目前也不存在任何训练好的权重或标注数据，所以 Phase 7 上线时实际跑的大概率就是 legacy。
- **【修改建议】** 写成硬契约：在 `public_comment` 路径上，Scorer 只要不是 `source="mlp"` 且通过校验，就**拒绝发评**（fail-closed），或强制回到 dry-run/人工审批。legacy 的 provocation 必须有确定性词表规则作为下限。验收用例要增加「模型缺失时公域发评 0 次」。

### P0-4　快慢情绪与资源态的持久化位置违反单一状态机契约
- **【位置/涉及模块】** §5.1、§5.2、§7.1 `scope_simulation_state.resource_mode`；`core/persona/state.py`、`global_state` 表
- **【具体问题】**
  1. `E_fast`、`M_slow`、`Ē_fast` 窗口、迟滞的「上一个资源态」和最小休眠计时，都没有对应的持久化列。`global_state` 现在只有 `mood`。
  2. 计划把**全局共享**的 `resource_mode` 放进了**按 scope 分行**的 `scope_simulation_state`，每个群会存一份可能互不相同的资源态，直接违反 AGENTS 契约 7（`global_state id=1` 是唯一事实来源）。
  3. 「严禁双写」和「兼容期同步映射给旧 `mood`」互相矛盾：要么 `mood` 列继续落盘（这就是双写），要么所有读 `row["mood"]` 的地方都要改。而 `lifecycle.py`/`reflection.py` 的 6 处整行 `save_state` 读改写会覆盖掉新字段。
- **【修改建议】** 快慢情绪和迟滞资源态只能作为 `global_state` 的新增列（随 P0-2 的某个 schema 版本落地），只由 `StateEngine` 写入。`mood` 列在过渡期定义为「只由 `StateEngine.save_state` 按公式写入的派生缓存列」，并列出全部写入方的改造清单。`scope_simulation_state` 删除 `resource_mode`。

### P0-5　Reducer 用单调时钟，但需要持久化的冷却、配额、退避不能用单调时钟
- **【位置/涉及模块】** §5.3 `now_monotonic`、§7.1 `cooldown_until`、§5.3「当日暂停主动发评」、Phase 1/2
- **【具体问题】** `time.monotonic()` 在进程重启后会重置。拿它算出来的 `cooldown_until` 落盘后再读回来，就没有意义了：退避可能失效（重启即解封，412 风控期间重新发评），也可能永久卡死。「当日暂停」和「日配额」还需要本地日历日。现有 `SlidingWindowRateLimiter`/`CircuitBreaker` 用的是 `time.time()` 且只存在内存里，计划也没有说明新旧时钟怎么切换。
- **【修改建议】** 写成规定：需要持久化的截止时间一律存 UTC 墙钟秒；单调时钟只用于进程内间隔（与 `TaskSchedule` 保持一致）。Reducer 同时接收 `now_wall` 和 `now_monotonic`。验收要增加「412 退避期内重启后依然拦截」「跨本地零点配额重置」两个用例。

---

## 三、P1（设计隐患）

### P1-1　Phase 4 把「已存在的能力」当成新建，真正缺失的人工审批却没有设计
- **【位置】** Phase 4；`adapters/bilibili/adapter.py`、`adapters/common/rate_limiter.py`
- **【问题】** dry-run、白名单、线程归属、单楼 ≤2（`BILI_THREAD_MAX_REPLIES`）、412 熔断都已经存在。AGENTS 契约 6 要求的「`BILI_DRY_RUN=false` 的人工审批」在代码里根本没有，计划只写了「接入人工审批」4 个字，没有交互入口（QQ 主人私聊指令？）、待审队列存储、超时和过期策略。
- **【建议】** Phase 4 改写成「现状差异清单 + 只补审批」：审批队列的存储、主人指令、TTL、审批后再走一次限流和熔断检查，以及「未审批前永不调用 `post_comment`」的测试。

### P1-2　风控决策从 Adapter 迁到核心：双重闸门、参数冲突、平台字段泄漏
- **【位置】** §3.1 最后一段、Phase 1、§5.3 退避
- **【问题】** (a) 迁移期 Adapter 的 `RateLimiter/CircuitBreaker` 和核心 Reducer 会同时生效，计划没写谁先谁后、何时删除哪一边。(b) 退避参数冲突：计划是 30min→2h→当日暂停，现有实现是连续失败 2 次就 6h 熔断。(c) 单楼止损按 `root_rpid` 计数，核心层拿不到这个字段（契约 12），需要不透明 thread key。(d) `max_thread_turns`、`daily_action_cap` 写进 `ChannelProfile` 以后，会和 `.env` 的 `BILI_THREAD_MAX_REPLIES` 构成两个事实来源。
- **【建议】** 明确最终退避参数，作为配置键写进 `.env.example`。Profile 中的配额值只能从 `Settings` 派生。核心层只接收 `thread_key: str`（不透明）。迁移期先让核心层只观察（shadow）并与 Adapter 判定比对，一致后再切换。

### P1-3　`ChannelProfile` 的定义位置和注入粒度不对
- **【位置】** §3.1、§4.1、目录树 `core/neural/contracts.py`
- **【问题】** `ChannelProfile` 是 Adapter 注入的跨层协议。放在 `core/neural/` 下，会让 adapters 依赖神经子包，也违背契约 14「`core/protocol.py` 是公共协议唯一定义位置」。另外 B 站一个 Adapter 承载 `passive_consume` 和 `public_comment` 两种模式，所以 profile 只能按事件或路径选择，不能像 `AdapterCapabilities` 那样做成类属性。计划里提到的 `RuntimeEvent` 全文没有任何定义。`interaction_mode`/`risk_tier`/`memory_*_scope` 都是裸 `str`，违反 AGENTS §4「优先 Enum」。
- **【建议】** 把 `ChannelProfile`、`InteractionMode(Enum)` 和 `RuntimeEvent` 放进 `core/protocol.py`，说明和 `AdapterCapabilities.is_public_channel` 的派生关系（profile 由 capabilities 和路径推导，禁止两者不一致），并补上 `RuntimeEvent` 的字段定义。

### P1-4　新情绪方程实际上放松了现有的防刷屏护栏，也改变了全部 cue 阈值
- **【位置】** §5.1；`state_math.py` 常数、`cue_renderer`
- **【问题】** 现有护栏是单群 20 分钟累计 ≤10、全局 20 分钟累计 ≤15。新规则「5 分钟 \|Σ\| ≤12」折算后 20 分钟可以达到 48，**防护明显变弱**。计划没说旧窗口是保留还是替换。`τ_fast=25min` 对比现有 2h 半衰期，会改变 `merge_slots` 里 `mood≤38/≥72` 等全部阈值的触发频率。`M_0` 没有吸收 `tomorrow_mood_bias`，夜间反思校准会失效。`Ē_fast` 用什么窗口求平均也没有定义。
- **【建议】** 明确保留现有群/全局 20 分钟窗口作为外层硬上限；`M_0 = mood_baseline + tomorrow_mood_bias`。Phase 6 的验收改为：用 `tools/simulate_state.py` 对比新旧方程下 P1–P7 各档位的分布，给出允许偏差。

### P1-5　资源态迟滞会和 `activity_mode` 形成两套事实来源；「P1 休眠拦截」位于硬门禁第一层，会误伤主人私聊
- **【位置】** §5.2、§二 Layer 1
- **【问题】** 新阈值 35/55/15/30 和 `_derive_activity_mode` 的 20/35/55 不对应，5 个以上消费方仍然按「休眠/犯困」字符串判断。Layer 1 把「P1 休眠拦截」放在所有逻辑之前；但现状是主人私聊在休眠期返回 `low_energy_brief_reply`（`should_respond=True`），按 Layer 1 执行就会变成拦截，和 §1「主人私聊响应确定性」自相矛盾。
- **【建议】** 二选一：要么让迟滞态直接驱动 `activity_mode`（只保留一个枚举），要么不引入新资源态。Layer 1 的休眠拦截要写明对显式指令和主人私聊的豁免，保持 `evaluate_response_gate` 的现有语义。

### P1-6　全局 `AttentionState` 在并发会话下会丢失更新
- **【位置】** §5.3
- **【问题】** 每个会话各持一把 `asyncio.Lock`（`brain_runtime.get_session_lock`），不同会话会并发执行。两个协程各自读到同一份 `attention` 快照，reduce 后先后写回，后写的会覆盖先写的。纯函数并不能解决共享可变状态的提交问题。
- **【建议】** `AttentionState` 的读、reduce、写入放进单独的全局锁临界区，且锁内不允许 `await`；或者改成单协程事件队列串行提交。补充并发测试。

### P1-7　`scope_simulation_state` 和监听窗口的「不落盘」设计冲突，热路径每条消息都写库
- **【位置】** §7.1、Phase 2
- **【问题】** `listening_window.py` 明确规定监听状态只在内存中维护，计划却要持久化 `listening_mode`。把重启前一个 5 分钟窗口恢复回来没有业务价值。另外，现有 SQLite 是单连接 + 全局 `RLock`，并在事件循环里同步执行；每条消息都写一次快照，会直接增加入站延迟。
- **【建议】** 只持久化跨重启有意义的字段（冷却截止、退避等级、当日配额已用量、残差），监听和社交瞬态继续留在内存。写入改为状态变化时才写，或合批写。

### P1-8　P1 睡眠巩固用「单事务批处理」，会阻塞主链路写入；「人工审批」也不可能在事务里完成
- **【位置】** §6.3
- **【问题】** 所有仓库共用一个 `sqlite3.Connection` 和一把 `RLock`。长事务期间，`messages` 写入和 `StateEngine.save_state` 都会被阻塞（主人深夜私聊也会卡住）。「对候选提交人工审批」是异步人类动作，不能放进同一个事务。
- **【建议】** 改成分批小事务，每批都幂等，并有 `status` 状态推进，中断后可以续跑。审批只负责把候选标记为 `pending_review`，在事务之外完成。验收要增加「巩固进行中收到消息，延迟不超过 X」的用例。

### P1-9　记忆表重复，主体也会丢失
- **【位置】** §6.2、§7.1
- **【问题】** (a) `relation_state` 和 `user_profiles`/`user_relations` 的职责边界没写。(b) `public_experience_log` 的「脱敏经历回流」和 `self_timeline`（已有 `sanitized_source_platform` 与 `watched_video`）重复。(c) `memory_candidates` 有 `user_id`，`deep_memories` 却没有，晋升时会丢掉记忆主体。(d) `deep_memories` 和 `owner_memories` 的撤回、级联关系没写（「联级失效」依赖的「已撤回正式记忆」到底指哪张表？）。(e) 新表用 `scope_id`，旧表用 `session_id`，同一概念出现两个列名。
- **【建议】** 每张新表写一行「为什么不能复用某张现有表」。经历回流直接复用 `self_timeline`，`public_experience_log` 只保留去重和止损审计（或者直接放进 B 站线程存储）。`deep_memories` 补上 `subject_user_id`。新表统一使用 `session_id` 列名。

### P1-10　ONNX 的 `to_thread` 超时并不能真正取消，会堆积线程
- **【位置】** §4.3
- **【问题】** `asyncio.wait_for(asyncio.to_thread(...), 0.2)` 超时后，后台线程仍在跑。高峰期持续超时会占满默认线程池，并拖慢其他使用 `to_thread` 的 I/O（例如图片处理）。
- **【建议】** 使用专用的单线程或小容量 Executor，并配合在途计数：在途数超过上限时直接走 legacy，不再提交新任务。另外增加冷启动预热和熔断（连续 N 次超时后，在一段时间内跳过编码）。

### P1-11　遥测和训练样本的隐私边界没有定义
- **【位置】** §4.3、目录树 `runtime/telemetry/`、`tools/ml_export_samples.py`
- **【问题】** 「脱敏 JSONL」写什么、不写什么都没有定义。群聊里第三方的原文、昵称、user_id 能否进入训练样本？保留多久？谁来清理？这和 AGENTS §3 敏感信息零泄漏、TokenLedger「不写正文」的先例都有冲突风险。
- **【建议】** 给出字段白名单（建议只存特征向量、哈希化的 scope、标签，禁止存原文），规定 TTL 与自动清理，并为遥测写入加上「禁止出现原文」的单测守卫。

### P1-12　Phase 内「刚引入就删除旧实现」，和自己定的三步清理纪律冲突
- **【位置】** Phase 6/7/8「本阶段验收后清理旧分支」 vs §8.2「转发期→停用期→删除期」
- **【问题】** 同一个 Phase 内既切换又删除，中间没有观察窗口。一旦出问题只能回滚代码，`.env` 开关回滚会失效（旧分支已被删除）。
- **【建议】** 删除统一推迟到下一版本（或 Phase 9 集中处理）。每个 Phase 只做「转发 + 开关」。

### P1-13　文档本身不符合 `AGENTS_PLAN_STANDARD.md`，并与姊妹计划存在双重事实来源
- **【位置】** 整份文档；`docs/future/mlp_simulation_memory_plan.md`、`bili_video_capabilities_plan.md`、`runtime_architecture_governance_plan.md`
- **【问题】** 缺少：执行前置要求、每个 Phase 的允许和禁止修改文件、配置项表格（默认值、取值范围、是否热重载）、停顿审查点、汇报格式。§4.3 的环境变量没有给出取值范围和热重载属性。同时，`mlp_simulation_memory_plan.md` 重复定义了相同的方程、Phase 8 残差和表结构，后续修订必然出现漂移。
- **【建议】** 本文只保留「总纲 + 硬契约」，删除和姊妹计划重复的公式、表结构细节，改为引用。每个落地版本另起 `docs/v0.6.x_<topic>_plan.md`，按标准补全各章节。

---

## 四、P2（可简化项）

| # | 位置 | 问题 | 建议 |
| :--- | :--- | :--- | :--- |
| P2-1 | Phase 2「入站序号、有序提交、等待预算」 | 属于 `runtime_architecture_governance_plan` 的范围，和神经仿真、记忆都无关；现有的会话锁加 `MessageDebouncer` 已经提供同会话串行 | 移出 v0.6.1，交给治理计划单独排期 |
| P2-2 | Phase 3 B 站官方摘要 | 和本设计书的主线（状态内核、隐私膜）没有依赖关系；`media_cache` 表结构不需要改，所谓「迁移」只是 `VideoReport.schema_version` 的 payload 兼容 | 交给 `bili_video_capabilities_plan` 独立版本；本文删掉「迁移 media_cache」这种容易误导的写法 |
| P2-3 | MLP-B（IM 节奏模型）、`MemoryScorer`、Phase 8 在线残差 | 没有标注数据，也没有采集管线（遥测默认关闭），训练脚本没有标签定义；现有 `pacing.py` 规则已经可用 | 延后到 v0.7+。v0.6.x 只做遥测采集（shadow），等有了数据、能评估 ROI 再立项 |
| P2-4 | `OnnxSentenceEncoder` | 只为 MLP-A 服务。MLP-A 在没有权重时整条链路都在空转，却带来 onnxruntime/tokenizers 依赖、模型分发和超时治理成本 | 在 MLP-A 有可用权重前不接入。provocation 先用确定性词表加规则 |
| P2-5 | `context_windows` 表（每次上下文选择都落一行审计） | 写放大大，目前没有消费方 | 改成 debug 级日志或采样写入，有回放需求时再建表 |
| P2-6 | 正交四区域 + 15 个事件枚举 + `wx`/`dy` 预留 | 当前只有 QQ 和 B 站；Listening 区域已有实现，Safety 区域已有熔断器 | 第一版 Reducer 只保留冷却、配额、退避和单楼止损（Phase 1 自己定的最小集合），事件枚举按需增加 |
| P2-7 | `MemoryScore`、`PacingDecision` 中的 `budget_hint`、`residual_applied` 等审计字段 | 在没有消费方的情况下预留，属于 AGENTS §6 明确禁止的「空壳占位」 | 等对应功能落地时再加 |
| P2-8 | 版本切分 v0.6.1/0.6.2/0.6.3 | 每个版本都混了「B 站功能」和「内核重构」两条线，任何一条卡住都会拖住整个版本。另外，`docs/v0.6.0问题收集.md` 里已有两项待办（启动时直接触发自主兴趣探索；按饱食度主动求投喂），设计书没有安排，会被重型 Phase 挤到后面 | 按主线切：v0.6.1 先收掉 v0.6.0 遗留问题，再做迁移框架 + scope_id + Reducer 最小集合 + 审批；v0.6.2 状态内核（双尺度情绪、迟滞）；v0.6.3 隐私膜和记忆。B 站摘要另走独立版本 |

---

## 五、阶段与验收缺口汇总

1. **Phase 0 缺少可执行产物**：「固定协议」应该落成具体文件（`core/protocol.py` 新类型 + `identifiers.py` 修订 + AGENTS 契约修订稿）和对应测试，而不是一段文字。
2. **Phase 1 先于 Phase 2**：Reducer 的配额、冷却在 Phase 1 没有持久化，「重启后配额不重置」在 Phase 1 无法验证。建议把迁移框架提前到 Phase 1，或者在 Phase 1 明确声明「配额只在内存中，重启归零」是已知限制。
3. **缺少的关键测试**：
   - v5 真实结构库升级到 vN 再回读，以及升级中途失败后从备份恢复；
   - `normalize_session_id` 对新 scope_id 保持不变（幂等）；
   - 公域在模型缺失、超时时发评 0 次（fail-closed）；
   - 412 退避期内重启依旧拦截；跨本地零点配额重置；
   - 并发两个会话同时更新 `AttentionState` 不丢失；
   - P1 巩固进行中主链路写入延迟有上限；
   - 新旧情绪方程下 P1–P7 档位分布对比（v0.6.0 新增的 `simulate_state.py`），以及 `eval_replay.py --dry-run --compare` 在 golden dataset 上的前后报告；
   - 遥测文件中不得出现原文或 user_id 的守卫。
4. **验收命令**：§8.3 只列了通用命令，没有每个 Phase 的定向测试文件名和通过标准，不满足 `AGENTS_PLAN_STANDARD.md` 的要求。
