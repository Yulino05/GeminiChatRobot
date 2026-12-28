# 运行时架构治理未来更新计划

> 整理自仓库原有未来计划与工程复核记录。实施时按 AGENTS.md 逐 Phase 执行。
>
> **总纲优先级**：跨平台渠道画像、单向隐私膜、神经策略分叉和 Adapter 与核心风控分工以《MUAI 跨平台单一生命体神经仿真与记忆架构设计书》为唯一事实来源。本计划只负责运行时顺序、能力门禁、持久化、观测和替换纪律。


---

## 合并来源：future_performance_observability_plan.md

# 性能观测与并发调度计划

> **状态**：未来版本候选，按本文替换迁移方案分 Phase 施工，完成验收前不切换正式实现
>
> **参考项目**：[LeisureLake/agy-hakimipara](https://github.com/LeisureLake/agy-hakimipara)
>
> **参考内容**：分段耗时、P50/P95、等待预算、预热复用和并发队列观测。[PERF349](https://github.com/LeisureLake/agy-hakimipara/blob/main/docs/PERF349.md)

## 目标

建立跨 QQ、B 站和后台任务共用的阶段性能观测，不改变业务决策，只提高延迟定位和容量评估能力。

## 观测阶段

```text
入站接收
→ 权限检查
→ 消息合并
→ 引用、昵称和媒体解析
→ 上下文召回
→ 模型等待
→ 发布门禁
→ 发送回执
```

每一阶段记录样本数、P50、P95、超时次数和取消次数。分位数按平台、会话类型、模型和任务类型分组，不能把不同阶段的分位数直接相加。

## 等待预算

为普通群消息、直接点名、明确看图、历史追问、B 站视频读取和后台学习分别配置等待预算。达到预算后返回已经完成的结果，未完成任务转入后台或静默降级。

## 并发调度

- 同一会话按入站序号顺序提交
- 不同会话可以并行解析和推理
- 预热任务不占用正式执行槽位
- 同一资源的在途请求合并，避免重复编码和重复读取
- 取消、撤回、超时和异常都必须释放序号与槽位

## 当前项目对应入口

- `core/brain_runtime.py`
- `core/reply_pipeline.py`
- `core/trigger_policy.py`
- `core/protocol.py` 的 `TaskSchedule`
- `core/llm.py` 的延迟结果

## 验收要求

- 同会话连续消息不乱序、不漏回、不重复回复
- P50/P95 统计使用固定离线样本可重现
- 超时后已完成文本仍可发布，未完成媒体不会阻塞全链路
- 并发取消后没有残留锁、定时器或等待序号
- 观测记录不包含完整私密消息、Cookie 或 API Key

## 不纳入当前阶段

- 不引入新的消息队列服务
- 不把性能指标作为自动改变回复策略的隐式输入
- 不为了观测改写现有消息协议和平台 ID 契约


---

## 合并来源：future_security_doctor_capability_plan.md

# 安全诊断与工具能力门禁计划

> **状态**：未来版本候选，按本文替换迁移方案分 Phase 施工，完成验收前不切换正式实现
>
> **参考项目**：[LeisureLake/agy-hakimipara](https://github.com/LeisureLake/agy-hakimipara)
>
> **参考内容**：PreToolUse 安全策略、发送目标双重白名单、SSRF 防护、出站脱敏和发布前隐私扫描。[项目安全说明](https://github.com/LeisureLake/agy-hakimipara#-)

## 目标

为当前已有的公开渠道隔离、`PublishGate`、B 站读取与评论风控、只读限流和受控发布补充统一的工具能力门禁与 doctor 诊断入口。

## 工具能力门禁

工具调用先经过 capability 检查，再进入具体动作：

```text
会话范围
→ 平台范围
→ 工具能力
→ 目标白名单
→ 额度与熔断
→ 参数清洗
→ 执行
```

能力名称建议使用稳定枚举，例如：

```text
read_message
read_bili_video
read_bili_comments
send_private
send_group
send_public
publish_bili_comment
```

公开读取、B 站官方摘要、B 站评论发布、主人私密路径和群聊动作必须拥有不同 capability 集合。模型不能通过修改工具参数绕过能力门禁。其他平台能力只在顶层总纲中预留，不进入当前施工排期。

Adapter 只负责协议、签名、限速、平台响应检测和执行结果，并把 412、429、验证码、线程归属失败等结果标准化上报。核心 reducer 与 `PublishGate` 负责冷却、日配额、`MAX_THREAD_TURNS`、风险状态和最终发布决策。

## Doctor 诊断

统一诊断入口检查：

- 配置文件和运行数据目录权限
- QQ 适配器连接、会话锁和发送回执
- B 站 Cookie、refresh token、WBI、读取接口和受控评论权限
- FFmpeg、模型文件和可选依赖
- SQLite schema、WAL 状态和缓存目录
- capability 白名单、发布门禁和熔断状态

每项检查返回状态、脱敏错误类别和建议动作。诊断默认只读，真实网络检查只能由显式 CLI 或受控管理入口触发。

## 隐私扫描

发布前扫描源码、测试、文档、日志样本和 Git 差异中的：

- QQ 号、群号和 B 站 UID
- Cookie、`SESSDATA`、API Key 和访问令牌
- 绝对路径和实例目录
- 高熵字符串
- 公开渠道中的 owner 线索

## 当前项目对应入口

- `core/protocol.py` 的 `PublishGate`
- `adapters/common/readonly.py`
- `adapters/bilibili/adapter.py`
- `tools/dev_cli.py`
- `tools/eval_replay.py`

## 降级策略

- doctor 失败不修改业务状态
- capability 配置损坏时默认拒绝高风险动作
- 安全扫描工具不可用时不得标记发布检查为通过
- 诊断网络超时只报告失败，不推进退避或分享状态
- 工具参数无法归一化时拒绝执行并记录脱敏原因

## 验收要求

- 公开渠道无法调用私聊、owner 记忆和主动发布能力
- B 站官方摘要读取模式无法调用评论和互动写接口，评论发布只能由专用 Adapter 在独立 capability 下执行
- 伪造目标 ID、跨群会话 ID 和缺失会话令牌均被拒绝
- SSRF、私网地址和超范围重定向由安全请求层拦截
- 诊断和扫描输出不包含凭据或完整私密文本


---

## 合并来源：future_incremental_persistence_update_plan.md

# 顺序提交、增量持久化与更新保留计划

> **状态**：未来版本候选，按本文替换迁移方案分 Phase 施工，完成验收前不切换正式实现
>
> **参考项目**：[LeisureLake/agy-hakimipara](https://github.com/LeisureLake/agy-hakimipara)
>
> **参考内容**：同会话顺序登记、局部 SQLite 更新、退出刷盘、代码与运行数据分离及差量更新。[项目 README](https://github.com/LeisureLake/agy-hakimipara/blob/main/README.md)

## 目标

降低多群并发下的写放大和乱序风险，同时确保代码更新不会覆盖实例、记忆、角色卡和凭据。

## 同会话顺序提交

入站消息在第一次异步解析前登记单调递增的会话序号。不同消息可以并行解析昵称、引用和媒体，同一会话必须按序提交：

```text
登记序号
→ 并行准备
→ 等待前序序号
→ 按序更新消息流水和上下文
→ 执行命令或进入回复队列
```

撤回、取消、超时和异常必须释放序号。迟到结果不得重新绑定到已经完成的序号。

## 增量持久化

- 首次启动或 schema 变化走全量初始化
- 正常运行只写变化的会话、摘要、记忆和状态行
- 增量失败时切换到全量事务
- 退出前执行一次校准刷盘
- JSON 导出只能作为低频兼容视图，最新状态以 SQLite 为准
- 删除操作必须有独立审计记录和版本校验

SQLite 迁移和备份继续使用 `sqlite3.Connection.backup()`，不能直接复制可能存在 WAL 的数据库文件。

## 代码与数据分离

建议明确两个路径：

```text
代码目录
  src / tools / prompts / tests

运行数据目录
  instances / memory.db / runtime / cache / credentials
```

更新只替换代码目录，保留运行数据目录。更新前生成版本和 schema 快照，失败时恢复代码版本，禁止通过删除数据库回滚。

## 当前项目对应入口

- `core/memory/database.py`
- `core/memory/migrations.py`
- `core/brain_runtime.py`
- `core/protocol.py` 的任务调度契约
- `instances/<id>/memory.db`

## 验收要求

- 200 个会话中只有一个会话变化时，未变化会话不产生写入
- 同一会话连续消息按本机接收顺序提交
- 进程异常退出后，数据库能恢复到最后一个完整事务
- 增量失败会自动走全量路径
- 更新测试确认实例记忆、角色卡、缓存和凭据路径未被覆盖
- 只读 `id_snapshot.md` 不被更新和恢复流程改写


---

## 合并来源：future_extension_boundary_plan.md

# 扩展边界与明确不纳入项

> **状态**：未来版本候选，作为架构约束记录
>
> **参考项目**：[LeisureLake/agy-hakimipara](https://github.com/LeisureLake/agy-hakimipara)

## 可借鉴的边界设计

参考项目将桥接服务、OneBot 客户端、工具服务、角色卡、运行数据和控制台分开。当前项目可以继续强化已有四层结构：

```text
core
adapters
integrations
skills / actions
```

新增能力必须选择明确层级：

- 平台协议放入 `integrations/`
- 平台胶水放入 `adapters/`
- 跨平台业务放入 `skills/`
- 确定性动作放入 `actions/`
- 通用门禁和公共协议放入 `core/`

## 适合引入的设计

- 只读探活工具和 doctor 检查
- 受限 capability 工具清单
- 运行数据目录隔离
- 扩展加载前的名称、路径和权限校验
- 扩展失败时隔离单个扩展，不影响核心对话

## 明确不纳入当前计划

- Antigravity 侧边栏、桌宠和客户端专属 Sidecar
- 动态第三方扩展市场
- 绑定 `agy` CLI 或特定客户端语言服务器
- 复制其配置文件、凭据文件或运行时数据库格式
- 通过动态脚本执行绕过 Python 核心门禁
- 让扩展直接导入 `core.brain` 或写入生产实例数据库

## 安全和许可证说明

该项目使用 PolyForm Noncommercial License 1.0.0。当前计划只吸收架构思路和可验证的工程模式，直接复制代码、资源、角色卡或 UI 前需单独核对许可证、NOTICE 和第三方资产授权。

## 验收要求

- 扩展模块不能破坏核心层级依赖
- 扩展异常不会阻塞消息主循环
- 扩展不能访问未授权实例目录
- 扩展不能绕过 `PublishGate`、身份隔离和公开渠道物理隔离
- 卸载扩展后核心功能和历史数据仍可正常读取

---

## 统一施工补充：替换迁移、兼容、回滚与清理

### 一、当前实现基线

本计划进入施工后，以下能力视为现有基线，替换时必须先建立行为回放：

- `core/brain_runtime.py` 已有后台任务、去重缓存和按会话创建的 `asyncio.Lock`，但没有入站序号和有序提交水位。
- `core/reply_pipeline.py` 当前会用会话锁覆盖上下文整理、模型调用和发送流程，替换时要保持同会话不乱序。
- `core/protocol.py` 已定义 `SessionScope`、`ExecutionResult`、`PublishGate`、`TaskSchedule`、`ChannelAdapter` 和入站消息协议。
- `core/llm.py` 已返回延迟和 Token 信息，后台失败已有静默降级入口。
- `core/memory/database.py` 逐操作写入 SQLite，`core/memory/migrations.py` 当前基线是 schema v5，备份已经使用 `Connection.backup()`。
- `core/media.py` 和 B 站读取链仍需要补充统一的目标校验、重定向校验和能力门禁。
- `tools/dev_cli.py` 还没有完整的只读 doctor 和仓库级隐私扫描入口。

### 二、固定契约与施工自由度

以下内容固定，内部队列类型、锁实现、指标存储和文件拆分由施工 Agent 自主选择：

- 同一 `SessionScope` 的提交顺序由入站序号决定，不由模型完成时间决定。
- 公开频道、显式指令、`PublishGate`、B 站 412 熔断和身份隔离继续由确定性代码负责。
- 能力门禁必须在动作执行前生效，模型参数不能扩大目标范围或绕过权限。
- Adapter 负责平台事实检测和执行，核心 reducer 负责跨平台风控决策。Adapter 可以保留防止重复请求的传输层快速熔断，但不能各自维护一套日配额、单楼轮次和跨平台冷却状态。
- 状态、消息、摘要和记忆的写入必须有明确提交边界，失败时保持业务状态不变。
- 观测数据不得包含完整私密消息、Cookie、API Key、提示词正文或可还原的身份信息。
- 运行数据与代码目录继续分离，更新和回滚不得改写只读 `id_snapshot.md`。

施工 Agent 可以自行决定序号对象、异步队列、指标聚合方式和 doctor 的命令参数，但需要在 Phase 计划中记录外部行为、迁移影响和验收结果。

### 三、统一施工排期（Phase 0 – Phase 9）

完整跨平台细则收口于顶层设计纲领。本排期只安排 QQ 与 B 站，其他平台只保留 `ChannelProfile` 和 `scope_id` 的未来扩展约定，不建立实施 Phase。

本排期拆分为三个维护版本：v0.6.1 交付 Phase 0 – Phase 3，v0.6.2 交付 Phase 4 – Phase 6，v0.6.3 交付 Phase 7 – Phase 9。Soma（中文代号“灵枢”）仅在 v0.7.0 发布时使用，不提前用于施工版本。

1. **Phase 0，协议与基线冻结**
   - 固定 `scope_id`、`ChannelProfile`、能力枚举、标准化平台风险事件、单向隐私膜和 `id_snapshot.md` 只读规则。
   - 建立同会话乱序、取消、超时、公共频道和数据库异常的离线回放。
2. **Phase 1，运行时门禁与 Reducer 最小骨架**
   - 建立 `core/simulation/reducer.py` 的最小实现，先支持冷却、平台日配额、风险状态和 `MAX_THREAD_TURNS` 单楼止损。
   - Adapter 只负责平台事实检测和执行，核心 reducer 与 `PublishGate` 负责风控决策。
   - 完成统一能力门禁、SSRF 防护、doctor 和隐私扫描基础。
3. **Phase 2，顺序提交与迁移底座**
   - 建立入站序号、有序提交、等待预算、取消释放和阶段观测。
   - 建立 schema 迁移、SQLite backup、dirty 集合和恢复框架，明确并迁移本阶段运行时状态表 `scope_simulation_state`，不提前迁移 `media_cache` 或新记忆表。
4. **Phase 3，B 站官方摘要读取与 `media_cache` 迁移**
   - 接入 B 站官方摘要 DTO、章节和字幕来源，转换为中立 `VideoReport`。
   - 只在本阶段迁移 `media_cache`，保持 `video:bili:<bvid>` 和时间线引用契约。
   - 官方摘要读取与未来评论发布保持独立能力和独立熔断状态。
5. **Phase 4，B 站评论能力安全骨架**
   - 接入评论接口的标准化检测、线程归属、dry-run、人工审批、严格白名单和发布门禁。
   - 在 Phase 5 的 `provocation` 信号与 Phase 7 的 `public_comment` 策略就位前，发评只能处于 `dry-run`、人工审批或严格白名单模式。
   - 将 412、429、验证码和风险拒绝转换为 reducer 事件，补充公域止损事件。
   - 建立 `public_experience_log` 的最小评论去重、线程止损和风险审计记录，正式脱敏经历回流放到 Phase 8。
6. **Phase 5，神经底座与 MLP-A**
   - 接入 `PerceptionFrame`、可选句向量编码和 MLP-A。
   - 允许 B 站公域执行兴趣匹配和 `provocation` 风险筛查，使用强情绪阻尼，不读取私域记忆，不写入私域关系。
7. **Phase 6，状态内核扩展**
   - 在最小 Reducer 之上追加双尺度情绪、施密特迟滞、全局 `AttentionState` 和 `INTERNAL_TICK`。
   - 完成本阶段验收后，清理被替换的旧状态写入分支，保留必要的兼容读取门面。
8. **Phase 7，策略分叉与 B 站公域发评**
   - 依次启用 `realtime_group`（QQ）、`passive_consume`（B 站）和 `public_comment`（B 站）。
   - 每种模式独立维护特征、模型产物、埋点、配额、延迟范围和回退路径。
   - 本阶段验收后清理被替换的旧节奏写入分支。通用公开渠道仍然没有主动发评能力。
9. **Phase 8，记忆与 P1 睡眠巩固**
   - 统一迁移 `relation_state`、`context_windows`、`memory_candidates`、`deep_memories`、`prospective_notes` 和 `public_experience_log`，所有候选表使用 `scope_id`。
   - 完成候选、人工确认、受控晋升、过期、撤回和单向公共经历回流。
   - 本阶段验收后清理被替换的旧记忆写入分支。
10. **Phase 9，最终兼容门面与废弃项清理**
   - 收敛 `StateEngine`、上下文选择和节奏入口的兼容门面。
   - 删除无引用的旧函数、旧写入路径、重复能力判断和废弃配置。
   - 保留历史数据库读取和迁移所需的兼容代码，完成最终回放、备份恢复和全量离线门禁。

### 四、顺序提交的详细规则

- 序号在完成去重和空消息检查后、进入需要异步处理的路径前分配。
- 被判定为重复的消息不产生新的业务提交序号。
- 同会话任务可以并行准备数据，但只有下一个可提交序号可以修改会话水位、状态、时间线和发送结果。
- 不同会话可以并行，预热任务和共享资源请求不得占用正式发布槽位。
- 超时或取消任务必须标记序号结果，避免后续序号永久等待。标记操作本身不能写入未完成的业务结果。
- 迟到的媒体结果只能被丢弃或进入受控缓存，不能覆盖已经发布的文本结果。
- 发送失败、发布门禁拒绝和模型失败都要区分完成值与失败信息，不得伪装成成功提交。

### 五、能力门禁和旧检查的替换

统一门禁落地后，现有分散检查按以下顺序处理：

1. 保留现有公共频道检查和 B 站适配器的专用保护，先在门禁中增加等价断言。
2. 将 `ActionContext`、AI 工具和媒体操作改为携带结构化能力请求。
3. 对 B 站官方摘要读取和评论发布分别设定能力名称、目标 allowlist、额度和熔断状态。
4. 离线回放确认门禁结果与原有公共频道物理隔离一致。
5. 删除已经由统一门禁覆盖且没有其他调用者的旧分支。仍承担平台专用保护的代码继续保留在适配器层。

能力门禁不能成为模型提示词输入，也不能由模型返回值修改。doctor 默认只读，真实网络探测必须由显式受控参数触发。

### 六、持久化迁移和回滚

- schema v5 到目标版本使用独立迁移函数，fresh 数据库和已有 v5 数据库都要测试。
- 迁移前创建 SQLite backup，迁移后验证表结构、索引、关键水位和历史消息数量。
- 增量失败时回退到完整事务，不复制 WAL 文件，不删除生产数据库。
- 写入协调器可以合并同一提交边界内的变化，但不能改变消息外部 ID 归一化和本地主键规则。
- 回滚只恢复代码、配置和数据库备份，不修改角色快照，不删除实例运行数据目录。
- 迁移兼容读取保留到所有受支持的历史数据完成验证，旧写入格式在旧路径删除阶段清除。

### 七、旧函数、接口和代码清理

清理过程需要保留可回滚版本，并由引用搜索和离线回放共同决定：

1. 为 `brain_runtime.py`、`reply_pipeline.py`、`trigger_policy.py`、`memory/database.py`、`memory/migrations.py` 和 `dev_cli.py` 建立旧入口清单。
2. 新入口先作为唯一正式写入路径，旧入口改为兼容包装或只读迁移入口。
3. 通过 `src/`、`tests/`、`tools/` 和文档搜索确认旧符号没有生产调用、动态导入或测试依赖。
4. 保留历史数据库读取和迁移所需的代码，删除旧写入格式、重复锁逻辑、重复能力判断和不可达分支。
5. 删除临时配置键前，完成一次完整离线回放、一次迁移恢复测试和一个受控运行观察窗口。观察窗口由施工 Agent 根据部署节奏确定并记录。
6. 清理后重新运行公共频道隔离、B 站读取与评论能力、任务取消、顺序提交、数据库恢复和全量单测。

### 八、回滚触发条件

出现以下任一情况时停止当前 Phase 并回退到上一个稳定入口：

- 同会话出现乱序、重复发布或永久等待序号
- 失败路径推进了分享、时间线、摘要或记忆水位
- 公开频道获得了私密上下文、工具或拆泡能力
- schema 迁移无法恢复完整事务
- 新路径访问未授权主机、私网地址或泄漏敏感数据
- B 站官方摘要异常影响现有视频详情、字幕或评论读取
- MLP 结果改变了硬门禁或绕过 `PublishGate`

回滚完成后保留失败样本和诊断输出的脱敏版本，修复后通过同一回放集再进入该 Phase。

### 九、最终验收

- `python -m unittest discover -s tests -v`
- `python tools/verify_offline.py`
- 对本轮修改的 Python 文件运行 ruff 和 mypy，工具未安装时明确记录未执行
- 同会话乱序、取消、超时和迟到媒体回放通过
- v5 数据库迁移、备份、恢复和失败回退通过
- 公共频道、B 站评论、官方摘要、AI 工具和媒体下载能力隔离通过
- doctor 和隐私扫描在离线环境运行，不读取真实密钥，不访问生产数据库
- `git diff --name-only` 只包含本 Phase 允许的文件，未触碰 `.env`、实例快照、生产数据库和版本日志

