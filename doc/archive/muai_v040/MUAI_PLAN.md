# MUAI v0.4.0 架构与施工规格书

> **文档状态**：修订定稿（已与 `ChatRobot` v0.3.1 现有分层架构、目录结构与核心模块对齐；含 Phase 0–5 实施清单、轻量快模型提示词规范与 P1–P7 张力短句规则）
> **施工边界**：纯 Python（3.9+）+ SQLite + Markdown 热更新 + 轻量纯 Python YAML 解析（`PyYAML`）；Phase 6 仅保留接口占位，不含任何抓取、登录态或视频解析实现。

---

## 一、总体架构与核心原则

### 1.1 定位与硬约束

* **产品定位**：轻量级跨平台数字伙伴框架（Single-instance digital companion），优先追求长期相处的克制感、连续性与“活人感”，而非客服式全能效率。
* **技术栈边界**：保持纯 Python（兼容项目当前 Python 3.9+）+ SQLite + Markdown 热更新，支持用户自带 API Key（BYOK）；允许新增轻量纯 Python 依赖 `PyYAML>=6.0` 用于解析预设与知识笔记的 YAML frontmatter（纳入 `ChatRobot/requirements.txt` 与 `pyproject.toml`）；禁止引入 PyTorch、向量数据库、ORM 重框架、重型 Web 框架或 `pickle` 序列化。
* **模型解耦**：禁止在代码中硬编码具体模型版本号；`model_id`、`temperature` 与思考预算（`thinking`）档位统一由配置文件或环境变量驱动（对接现有 `Settings` 热重载，并对不支持 `ThinkingConfig` 的模型自动安全降级）。
* **单窗口 + 只读感官源**：高自由度 IM（现有 QQ / NapCat，后续可按需扩展 Telegram / Discord / 本地 Web 或移动端 App）承担聊天与主动分享；B 站严格限定为低频、只读的自主搜索与理解输入源，不参与公域评论与私信互动。

### 1.2 心理三元概念与工程落点

设计文档与代码注释中保留“本我 / 自我 / 超我”以便理清职责；**实际拼装进运行期 Prompt 正文与 `preset.md` 正文时，必须全部翻译为朴素平实的功能描述**，禁止出现心理学专有名词，避免诱导模型演内心戏。同时将三层冲突仲裁下沉到本地确定性代码，云端模型只接收一份结算后的单一态势指令。

| 心理层 | 工程落点 | 可变性 | 本地 0 Token 负责内容 | 传给云端模型的内容 |
| :--- | :--- | :--- | :--- | :--- |
| **本我（先天底色）** | `instances/<instance_id>/id_snapshot.md` | 正式封存后只读锁定 | 存储 6 组粗粒度旋钮系数（敏感度、作息、主动度、好奇心、表达/反思偏好、主人私聊放宽幅度） | 几句具体可观测的说话习惯 + 3–4 组“不要 → 改成”对照样本 |
| **自我（动态成长）** | `core/state.py`、`interests.py`、`timeline_store.py`、`reflection.py`、`lifecycle.py`、`knowledge_maintainer.py` | 随经历持续演化 | 物理信号采集、阻尼衰减、限幅、兴趣权重与衰减、时间线检索、钩子复核 | 结算后的单条态势短句（P1–P7）+ 少量脱敏近期经历 |
| **超我（外部边界）** | `AdapterCapabilities`、隐私隔离过滤、调度门禁、`validate` 校验层 | 由宿主显式维护 | 公开渠道物理剔除私密记忆、单群时间窗限幅、静音时段与主动退避、可信度越权拦截 | 仅保留极短语言边界（不跨会话提私事），不再堆砌长禁令 |

**仲裁优先级（本地硬执行）**：外部硬边界（超我） > 当下处境与状态（自我） > 先天冲动（本我）。

### 1.3 “蓝图预设”与“生命实例”分离

采用**克隆封存而非动态引用**，防止上游升级预设破坏已有伙伴：

* **预设蓝图（`presets/`）**：纯声明式静态包（YAML frontmatter + Markdown 正文 + 可选静态装饰资源），严禁包含可执行代码、特定平台规则或重型领域知识。初期维持 3–5 份（最小起步 2 份）在节奏、探索欲与克制感上拉开差异的样板。
* **6 个粗粒度旋钮**：
  1. 情绪基线与波动敏感度
  2. 作息节律与精力消耗/恢复速率
  3. 社交主动度与被忽略退避速度
  4. 好奇心（自主冷门探索比例与温和分歧度）
  5. 表达与反思偏好（短句/精炼度、日记口吻、预留视频关注点）
  6. 主人私聊放宽系数（`owner_dm_leniency`：仅作用于低 `social_battery` 时的主人私聊被动回复门槛）
* **试聊预览期（`preview`）**：实例化前仅在内存中加载原型供用户试聊数轮确认节奏与语气，不创建正式实例目录、不写正式时间线与长期记忆。
* **正式封存（`seal`）**：确认满意后完整复制选中预设至 `instances/<instance_id>/id_snapshot.md`，写入封存时间戳与 SHA-256 指纹并设为只读保护。重改核心性情等价于新开实例。

### 1.4 目录增量布局（对齐现有 `ChatRobot/` 仓库结构）

本仓库采用“根目录放文档/更新日志/启动脚本 + `ChatRobot/` 放源码与运行期数据”的布局，MUAI 增量目录直接落位在 `ChatRobot/` 下，不破坏既有路径：

```text
doc/
├── MUAI_PLAN.md                           # 本架构与施工规格书
├── MUAI_RULES.md                          # 施工硬约束
└── MUAI_perset.md                         # 及其猫预设样板草稿（落位后移至 ChatRobot/presets/jiqimao_v1/preset.md）

ChatRobot/
├── presets/                               # 可分发、纯声明式的预设蓝图
│   └── <preset_name>/
│       ├── preset.md                      # YAML 6 组旋钮 + 说话习惯与正反样本 + 可选 P1–P7 覆盖池
│       └── assets/                        # 可选静态装饰（如风格表情包，不含代码）
│
├── instances/                             # 运行期实例目录（除 .gitkeep 外加入 .gitignore）
│   ├── .gitkeep
│   └── <instance_id>/
│       ├── id_snapshot.md                 # 初始化克隆封存的只读快照（带 SHA-256 指纹）
│       ├── Memory.db                      # SQLite：沿用旧表 + 全局状态、时间线、兴趣、媒体缓存、schema_version
│       ├── knowledge/auto_learned/        # 人类可读可改的 Markdown 共同经历/梗/参考笔记（与外部领域知识库隔离）
│       └── snapshots/                     # 定期轻量 zip 快照，便于记忆跑偏回滚
│
├── data/                                  # 既有单实例兼容目录（未配置 ACTIVE_INSTANCE_ID 时默认继续使用）
│   ├── Memory.db                          # 历史聊天库（首次封存实例时支持无损导入/备份至 instances/<id>/Memory.db）
│   └── Knowledge.db                       # 既有外部领域技能向量库（如星际公民攻略技能）
│
├── prompts/                               # 通用运行期模板（严禁硬编码特定角色名、无 // 注释、无 JSON 样例）
│   ├── llm_prompts.md                     # [既有] 工具/兜底/气泡/PASS/联网等模板（继续由 PromptTemplateManager 管理）
│   ├── persona.md                         # [既有] 未启用实例时的回退人设；启用封存实例后由 id_snapshot.md 接管
│   ├── summary_prompt.md                  # [既有] `/总结` 模板
│   ├── dialogue_cue_template.md           # Phase 1：固定前缀 + 动态尾部态势模板
│   ├── interest_prompt.md                 # Phase 2：兴趣演化与反回音室评估
│   ├── reflection_prompt.md               # Phase 3：夜间反思与慢语义校准
│   ├── drift_check_prompt.md              # Phase 3：独立周度漂移检查
│   ├── proactive_prompt.md                # Phase 4：主动分享钩子评估与文案
│   ├── knowledge_prompt.md                # Phase 5：共同记忆与知识维护
│   └── skills/
│       ├── star_citizen_guide.md          # [既有] 星际公民攻略技能提示词
│       └── video_watcher.md               # Phase 6（预留）：独立视频理解提示词
│
└── src/
    ├── core/
    │   ├── identifiers.py                 # [既有扩展] Phase 0：在现有命名空间 ID 基础上补充 is_owner_dm
    │   ├── config.py                      # [既有扩展] Phase 0：复用 owner_users，新增实例与双档模型/思考预算配置
    │   ├── protocol.py                    # [既有扩展] Phase 0：新增 AdapterCapabilities 数据类与默认声明
    │   ├── instance_manager.py            # Phase 0：preview / seal / verify_snapshot / 旧库导入
    │   ├── state.py                       # Phase 1：全局状态机 + 本地物理启发 + P1–P7 短句合成
    │   ├── interests.py                   # Phase 2：兴趣演化、冷门探索配额与唤醒词导出（并入 ContextAttentionEngine）
    │   ├── reflection.py                  # Phase 3：夜间反思、慢校准与周度漂移检查
    │   ├── lifecycle.py                   # Phase 4：主动分享调度、防打扰退避与惰性补算（复用 brain._adapters）
    │   ├── knowledge_maintainer.py        # Phase 5：prepare → validate → commit 与快照回滚
    │   └── memory/
    │       ├── database.py                # [既有扩展] Phase 0：接入 schema_version 幂等迁移入口
    │       ├── migrations.py              # Phase 0：幂等 SQLite 迁移（兼容 v0.3.1 旧库）
    │       ├── timeline_store.py          # Phase 1：自我时间线存储（继承 BaseRepository，挂载到 MemoryStore）
    │       ├── interest_store.py          # Phase 2：兴趣存储与白盒管理（继承 BaseRepository，挂载到 MemoryStore）
    │       └── asset_store.py             # [既有扩展] Phase 6 预留：新增通用 media_cache 表
    ├── adapters/                          # [既有扩展] NapCatAdapter 等声明 AdapterCapabilities
    ├── actions/bili_search.py             # Phase 6（预留）：只读搜索工具接口占位
    └── skills/video_watcher/              # Phase 6（预留）：视频报告契约占位
```

### 1.5 双端边界、统一 ID、既有模块啮合与 `AdapterCapabilities`

* **统一 ID 规范（复用既有 `core/identifiers.py`）**：现有项目已实现 `qq:group:<id>`、`qq:dm:<id>`、`qq:user:<id>` 等平台命名空间规范与归一化函数，Phase 0 直接在同一模块补充 `is_owner_dm(session_id, owner_users)` 及媒体资源键约定（如 `bili:video:<bvid>`），并复用 `Settings.owner_users`（`OWNER_QQ` 兼容新增别名 `OWNER_IDS`）。
* **`AdapterCapabilities` 数据类（扩展 `core/protocol.py`）**：在 `PlatformAdapter` 基类上提供安全默认 `capabilities: AdapterCapabilities = AdapterCapabilities()`，避免破坏现有适配器与单测；每个具体适配器按能力覆写声明：
  * `supports_proactive: bool = False`（是否允许主动发消息；`NapCatAdapter` 声明为 `True`）
  * `proactive_window_hours: int | None = None`（允许主动触达的时间窗口，无限制时为 `None`）
  * `supports_markdown: bool = False`（不支持时发送前需剥离 Markdown 标记；`NapCatAdapter` 声明为 `False`）
  * `is_public_channel: bool = False`（为 `True` 时物理剔除所有私密与主人记忆，并限制 P1–P7 输出）
* **与既有核心链路的协作边界**：
  * **状态机 vs 既有冷却/注意力**：`core/state.py` 作为上游调制器接入 `BotBrain`，向既有 `DynamicInterjectionTracker` 与 `ContextAttentionEngine` 输出响应门槛倍率/沉默门禁，不重复实现群冷却或活跃窗口；**显式斜杠/管理指令（如 `/帮助`、`/状态`、`/静音`、`/总结`）始终由确定性命令路由放行，不受低精力/休眠静默拦截**。
  * **实例记忆 vs 既有领域技能库**：`ChatRobot/knowledge/` → `Knowledge.db` 继续专职外部领域技能（如 `StarCitizenGuideSkill`）；`ChatRobot/instances/<id>/knowledge/auto_learned/` 专职伙伴自身的共同经历、内部梗与参考笔记（Markdown + SQLite FTS5，零 Embedding 依赖）；既有 `/学梗`（`session_memes`）与 `prompts/memes.txt` 继续兼容，检索时与 Phase 5 `memes` 合并去重。
  * **后台任务错误治理**：Phase 2–5 所有后台 LLM 调用统一接入既有 `LLMErrorReporter`（记录 `ChatRobot/logs/llm_errors.log` 并按冷却私聊通知主人），后台异常静默降级，严禁阻断主聊天循环。
  * **单实例平滑升级**：未设置 `ACTIVE_INSTANCE_ID` 时，系统保持 v0.3.1 原样（继续读写 `ChatRobot/data/Memory.db` 与 `prompts/persona.md`）；启用实例时，支持将既有 `ChatRobot/data/Memory.db` 备份并无损迁入 `ChatRobot/instances/<id>/Memory.db`。

### 1.6 可选轻量决策扩展点（二期预留，本轮不实现）

* 决策层保持接口可插拔：默认使用确定性 `HeuristicPolicy`（零依赖、冷启动基线）；未来如需捕捉多特征非线性交叉关系，可离线用 PyTorch 训练微型 MLP 并导出为纯 JSON / NumPy 权重（挂机端零 PyTorch 依赖，避免 `pickle`）。
* 无论使用启发式还是微型网络，**所有硬门禁（隐私隔离、时间窗限幅、静音休眠、退避熔断）必须始终由确定性代码执行**，学习型模块仅输出平滑软倾向并保留回退开关。

---

## 二、P1–P7 张力短句合成规则（`synthesized_tone_cue`）

为了在不增加额外 Token 开销、不引入心理学术语的前提下保留“想说但收住”“有点倦但愿意接熟人”的微妙张力，`synthesized_tone_cue` 放弃扁平形容词，统一采用**18–32 字三拍短句**（单轮上限 40 字）。

### 2.1 三拍统一句式

```text
{念头或底色}，{现实制约与转折}，{当下收束动作}
```

短句仅描写**态度上的拉扯**，篇幅与节奏刻度独立放在旁边的 `倾向` 字段中，两者不重复。

### 2.2 本地 0 Token 四槽位归并

每次拼装动态尾部前，本地将全局水位与当前会话物理信号归并为 4 个正交槽位：

* **`impulse`（此刻兴致）**：`high`（命中高分兴趣、对方持续热络或情绪偏高）/ `mid` / `low`
* **`drain`（当下阻力）**：`energy_low`（精力见底或进入休眠）/ `social_low`（仅社交电量偏低）/ `mood_low`（情绪偏低）/ `none`
* **`relation`（会话范围）**：`owner_dm`（主人私聊被动回复）/ `group_normal`（普通群聊）/ `public_readonly`（公开渠道）
* **`reciprocity`（对面投入感）**：`warm`（话密或追问明显）/ `cool_short`（明显冷短或间隔很久）/ `quiet_heavy`（字数偏低且近期反思标记过“表面平静但可能低落”）/ `normal`

> **跨会话隔离红线**：这 4 个槽位只读取全局数值水位与**当前会话本身**的物理信号，严禁写入其他群聊或私聊的诱因原话、人物或事件。

### 2.3 P1–P7 优先级与默认中性模板池

按 `P1 → P7` 顺序匹配，**单轮最多命中 1 条主矛盾**，命中即停；无明显反差时落回 `P7` 平稳基线（平时应占多数对话，避免显得矫情）。

| 优先级 | 本地触发条件 | 张力类型 | 默认中性模板池（每次抽 1 条） | 配套 `倾向` 参考 | 允许用于 `public_readonly` |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **P1** | `drain == energy_low`（含休眠期；**对 `owner_dm` 同样不放宽**） | 想撑着但真困了 | ① 眼皮快合上了，实在提不起精神，勉强应一声准备去歇着<br>② 犯困犯得厉害，话到嘴边懒得展开，简短回完收尾 | 半句到 1 句，带一点倦意 | 否（公开场景按休眠直接拦截或静默） |
| **P2** | `drain == social_low` 且 `relation == owner_dm` | 懒得营业但愿意接熟人 | ① 有点倦了本来懒得搭理人，但对着熟人还是愿意接两句<br>② 社交电量不大够，外面懒得凑热闹，这边就松弛搭个腔 | 1 句偏短，语气软些但不装满血 | 否 |
| **P3** | `impulse == high` 且（`drain == social_low` 或 `reciprocity == cool_short` 或深夜） | 挺来劲但收住了 | ① 对这事其实挺来劲，但眼下对面兴致一般或时段偏晚，收住半句别硬聊<br>② 心里攒了点吐槽欲，怕说多了显得吵，挑最实在的一句抛出来 | 1 句，克制、留半截话头 | 是 |
| **P4** | `drain == mood_low` 且 `reciprocity == warm` | 闷着但被带松了半口 | ① 原本兴致不太高，被这话稍微带松了一点，但还没到全嗨起来<br>② 心里有点沉，不想扫兴就顺着接一点，语气别刻意装开心 | 1 句，平实微暖 | 否 |
| **P5** | 命中高分兴趣且预设独立/分歧度较高（可选含“保留意见”备注） | 好奇但没完全认同 | ① 对这个点挺好奇，但没完全被说服，随口提个不同角度别较真<br>② 觉得挺有意思，又有点想小声唱反调，轻点吐槽就行 | 1–2 句，带一点个人偏向 | 是 |
| **P6** | `reciprocity == quiet_heavy` | 看出不对劲但克制不追问 | ① 对面话少得有点静，像压着点事，先轻声接住、别连环追问<br>② 感觉气氛偏低，不硬讲大道理也不强行哄，稳稳陪一句就好 | 1 句，稳、不反问 | 否 |
| **P7** | 其余平稳情况 | 平稳基线（日常留白） | ① 正常状态，顺着语境随口接<br>② 挺闲适的，想到哪聊到哪<br>③ （仅限低电量群聊偶发漏过）没太大说话欲，简短应个声或丢个短词 | 1–2 句自然口语 | 是 |

### 2.4 预设覆盖与防复读运行期细节

* **预设覆盖**：`core/state.py` 只负责选出 `P1–P7` 编号，不写死角色口吻。`preset.md` 可选提供部分档位的覆盖短句池，未配置时自动回落上表默认中性池。
* **去重（`last_cue_id`）**：运行态记录上一轮使用的模板 ID（如 `P2_v1`）；若连续两轮命中同一档位，优先抽取同档位内的其他变体。
* **滞回与轻度随机门**：对 `P3–P5` 可叠加轻度概率门控（支持注入随机种子以便离线单测），减少临界值反复横跳与机械感。
* **短句红线**：所有 `synthesized_tone_cue` 模板长度不超过 40 字；不含心理学术语、不含 `mood=28` 等数字分值、不含“不要像客服”类硬禁令。

---

## 三、Flash-Lite 提示词通用规范

针对轻量、高吞吐、低延迟模型（如 Gemini Flash-Lite 档位）常见的近因偏置、总结腔倾向与 JSON 解析报错问题，全项目提示词统一遵守以下规范：

### 3.1 动静分离的三段上下文结构

1. **固定前缀（`system_instruction`，几乎不变以命中前缀缓存）**：只放固有说话习惯、预设自带的 3–4 组“不要 → 改成”对照样本、极短底线。**严禁混入当前时间、实时数值水位或最近时间线。**
2. **中段历史**：仅放入当前会话范围内的脱敏近期对话记录。
3. **动态尾部（紧贴最新一条消息前，压至 100 字内）**：利用近因偏置注入本轮单条 P1–P7 态势短句与至多 1–2 条脱敏近期事件，确保语气与篇幅倾向稳定生效。

### 3.2 五条核心编写纪律

1. **用可观测行为代替抽象形容词**：少写“松弛、嘴硬心软、有分寸”，改写为具体句长、口语习惯与 2–4 组极短“不要 → 改成”正反对照样本。
2. **全面使用原生 Structured Outputs**：所有后台任务（Phase 2 / 3 / 4 / 5）通过 API 的 `response_mime_type` 与 `response_schema` 强制约束输出结构。**提示词正文严禁手写 JSON 格式样例或 `//` 注释。**
3. **枚举化收窄自由度**：分值变化、偏移档位与标签尽量使用离散枚举（如 `-10 / -5 / 0 / 5 / 10` 或 `-2..+2`），减少轻量模型打分飘忽。
4. **先客观评估、再下决定**：判断类任务按“评估依据字段 → 布尔决策字段 → 生成文案字段”排序（如先 `hook_quality` 后 `should_send`、先 `reason_tag` 后 `action`），并在代码层二次硬复核。
5. **明写“允许忽略”的退路**：筛选与归档类提示词必须明确“普通寒暄、信息不足或不确定时优先输出空数组 / `ignore` / `0`”，降低脏数据写入率。

### 3.3 模板禁项与分层约束（需纳入自动化正则验收）

* **所有 MUAI 通用模板（`ChatRobot/prompts/dialogue_cue_template.md`、`interest_prompt.md`、`reflection_prompt.md`、`drift_check_prompt.md`、`proactive_prompt.md`、`knowledge_prompt.md`、`skills/video_watcher.md`）与 `ChatRobot/presets/*/preset.md` 正文中，一律禁止出现**：
  * `本我` / `自我` / `超我` / 独立英文词 `Id` / `Ego` / `Superego`
  * `//` 行注释
  * 手写 JSON 代码样例块
* **角色名解耦边界（通用模板 vs 角色预设）**：
  * **通用框架模板（`ChatRobot/prompts/*.md`）**：严禁硬编码任何具体角色名（如“及其猫 / 暮暮 / 糖猫”），统一通过 `{{persona_name}}` 注入。
  * **角色预设蓝图（`ChatRobot/presets/<preset_name>/preset.md`）**：角色的显示名与昵称统一声明在 YAML frontmatter 的 `display_name` / `aliases` 中；**正文禁止重复写“你是「XXX」”或硬编码其他旧角色名**（固定前缀的“你是「{{persona_name}}」”由 `dialogue_cue_template.md` 统一拼装），避免双重自我介绍与改名失同步。
* **既有 `ChatRobot/prompts/llm_prompts.md` 的过渡策略**：现存 `profile_extract_prompt` / `owner_memory_extract_prompt` 仍含历史 JSON 格式说明，本轮优先保障全部新增 MUAI 模板与 `preset.md` 100% 符合规范，既有提炼模板可作为独立小重构迁移至原生 Schema。

---

## 四、分阶段实施清单（Phase 0–6）

| 阶段 | 模块 | 核心文件 | 执行依赖与并行边界 |
| :--- | :--- | :--- | :--- |
| **Phase 0** | 契约、预设封存与迁移 | `presets/`、`instances/`、`identifiers.py`、`instance_manager.py`、`migrations.py`、`AdapterCapabilities` | 串行最先执行 |
| **Phase 1** | 全局状态机、时间线与对话模板 | `core/state.py`、`timeline_store.py`、`prompts/dialogue_cue_template.md` | 串行（依赖 Phase 0） |
| **Phase 2** | 可培养兴趣与反回音室 | `core/interests.py`、`interest_store.py`、`prompts/interest_prompt.md` | 依赖 Phase 1 接口；可与 Phase 5 并行 |
| **Phase 3** | 夜间反思与周度漂移检查 | `core/reflection.py`、`prompts/reflection_prompt.md`、`prompts/drift_check_prompt.md` | 建议在 Phase 1+2 合入后执行 |
| **Phase 4** | 主动日常分享与防打扰 | `core/lifecycle.py`、`prompts/proactive_prompt.md` | 依赖 Phase 1 稳定 |
| **Phase 5** | 自我知识库与快照回滚 | `core/knowledge_maintainer.py`、`prompts/knowledge_prompt.md`、`snapshots/` | 依赖 Phase 0 契约；可与 Phase 2 并行 |
| **Phase 6** | B 站只读搜索与视频理解（预留） | `actions/bili_search.py`、`skills/video_watcher/`、`prompts/skills/video_watcher.md` | 本轮仅建接口桩，不含联网实现 |

---

### Phase 0：基础契约、本我预设蓝图与实例封存

**实施清单：**
1. 至少编写 2 份节奏、探索欲与克制感拉开差距的最小 `preset.md` 样板（例如安静观察型与好奇活跃型），YAML frontmatter 规范如下：

```yaml
preset_id: quiet_observer_v1
version: "1.0.0"
display_name: "安静观察型"
baseline_model_note: "按轻量快模型短句口语调校"

knobs:
  mood_baseline: 58             # 0-100
  mood_sensitivity: 0.45        # 0.1-1.5
  energy_drain_rate: 1.0        # 0.5-1.5
  energy_recover_rate: 1.0      # 0.5-1.5
  sleep_hours: [1, 8]           # 本地时段左闭右开
  proactive_level: 0.30         # 0.0-1.0
  ignored_backoff_threshold: 2  # 1-5
  curiosity_ratio: 0.25         # 0.0-1.0（独立冷门探索配额权重）
  mild_dissent_level: 0.40      # 0.0-1.0（温和分歧倾向）
  reply_conciseness: 0.80       # 0.0-1.0（越大越精炼）
  diary_tone: "calm_brief"      # 简短风格标签
  video_focus: "details_and_mood" # 预留给 Phase 6
  owner_dm_leniency: 0.55       # 0.0-1.0（仅低 social_battery 被动回复生效）

cue_overrides:
  P2:
    - "有点累了不想多说，但看到熟人消息还是回一句，淡淡的就好"
    - "今天有点耗电，懒得展开聊，松弛搭个腔就行"
```

2. `preset.md` 正文采用明确分节（`【性情与表达习惯】` 对应 `{{innate_traits_concrete_habits}}`，`【参考语气（不要照抄原话）】` 对应 `{{few_shot_contrast_pairs}}`，中间可附行为/边界小节一并归入习惯段），严禁出现心理学术语、严禁在正文重复写“你是「XXX」”。
3. 实现 `instance_manager.py`：`preview`（内存试聊，不落库）、`seal`（完整复制为只读 `id_snapshot.md` + 时间戳 + SHA-256 指纹，并支持无损迁移/备份既有 `ChatRobot/data/Memory.db`）、`verify_snapshot`（篡改即抛错）、`parse_preset_sections()`（提取 frontmatter 与正文习惯/正反样本段）。
4. 扩展现有 `core/identifiers.py`（补充 `is_owner_dm`）与 `core/protocol.py`（新增 `AdapterCapabilities` 并在 `NapCatAdapter` 显式声明）。
5. 实现 `core/memory/migrations.py` 并接入现有 `SQLiteDatabase`（带 `schema_version` 表），无损保留既有 `messages` / `user_profiles` / `owner_memories` / `image_cache` / `session_memes` 数据，并预建 `global_state`、`self_timeline`、`interests`、`media_cache` 表结构。
6. 扩展现有 `core/config.py`（`Settings`）：复用 `owner_users`（支持 `OWNER_IDS` 作为 `OWNER_QQ` 的多平台别名），新增 `ACTIVE_INSTANCE_ID`、`GEMINI_BG_MODEL`（默认回退 `GEMINI_MODEL`）、`GEMINI_CHAT_TEMPERATURE`、`GEMINI_BG_TEMPERATURE`、`GEMINI_THINKING_BUDGET`、`GEMINI_BG_THINKING_BUDGET`（不硬编码模型版本）。
7. 将 `PyYAML>=6.0` 加入 `ChatRobot/requirements.txt` 与 `pyproject.toml`，并将 `ChatRobot/instances/*`（保留 `!ChatRobot/instances/.gitkeep`）加入 `.gitignore`。

**核心验收：** 修改源 `preset.md` 不影响已封存实例；篡改 `id_snapshot.md` 触发校验异常；旧 `Memory.db` 连续迁移两次无损；`preview` 不产生正式目录与记录；正则扫描无禁项。

---

### Phase 1：全局状态机、纯本地物理启发、时间线与对话模板

**实施清单：**
1. **全局单一状态槽**：`Memory.db` 的 `global_state` 表仅维护一份 `mood`（0–100）、`energy`（0–100）、`social_battery`（0–100）、`activity_mode`（`活跃` / `摸鱼` / `犯困` / `休眠`）、`last_active_ts`、`tomorrow_mood_bias`（默认 `0`）、`last_cue_id`，以及供 P6 使用的 `owner_signal_note`（`TEXT | NULL`）与 `owner_signal_expires_ts`（`INTEGER`，由 Phase 3 写入、到期自动失效）。
2. **纯本地 0 Token 物理启发采集**：提取回复间隔、连发条数、时段、静默时长、相对字数比（本轮字数 ÷ 发送者历史均值）、感叹号/问号密度、表情包/图片占比、引用/追问标记、兴趣词命中钩子（Phase 2 挂载前默认空）；关键词表仅作最弱权重兜底。结算幅度读取封存快照中的旋钮系数。
3. **三道硬护栏**：
   * **单群时间窗限幅**：同一群聊在约 15–30 分钟窗口内，累计对全局 `mood` / `social_battery` 的拉扯封顶。
   * **只共享水位不透传诱因**：跨会话不携带其他群聊原话、人物或事件；`is_public_channel=True` 时物理剔除所有私密与主人记忆。
   * **微步长与快回弹**：偏离基线越远回弹力越强，临时情绪扰动半衰期控制在约 1–3 小时。
4. **响应门槛与既有链路组合**：采用平滑曲线 + 可注入种子的轻度抖动，作为上游调制器输出给 `BotBrain`（配合既有 `GroupCooldown` / `DynamicInterjectionTracker` / `ContextAttentionEngine`）。
   * 显式斜杠/管理指令（`/帮助`、`/状态`、`/静音`、`/总结` 等）：走确定性命令分支，不受状态静默拦截。
   * 普通群聊：低 `social_battery` 时大幅抬高沉默门槛。
   * 主人私聊（被动回复）：按 `owner_dm_leniency` 放宽门槛，但保留真实疲惫余温（命中 P2），不切回满血客服腔。
   * 低 `energy` / 休眠期：`owner_dm_leniency` **不生效**（命中 P1）。
5. **P1–P7 张力短句合成**：按第二节规则输出 `synthesized_tone_cue` 与配套 `倾向`，维护 `last_cue_id` 去重。
6. **自我时间线（`timeline_store.py`）**：继承 `BaseRepository` 并挂载至 `MemoryStore`，字段包含 `timestamp`、`sanitized_source_platform`、`event_type`、`first_person_summary`、`source_ref_id`、`mood_tag`，严禁写入隐私原话。

**提示词模板（`prompts/dialogue_cue_template.md`）：**

```markdown
<!-- FIXED_PREFIX_SYSTEM_INSTRUCTION -->
你是「{{persona_name}}」，在聊天窗口里和熟人发消息。

【说话习惯】
{{innate_traits_concrete_habits}}
- 说话像平时打字：通常 1–2 句短话，少用“其实、总的来说、确实如此、我理解你”。
- 没必要每句话都给足信息量；允许只回一个词、吐槽半句或随口接梗。
- 除非对方明确在问问题，否则不要习惯性用“你觉得呢？/今天怎么样？”之类反问句收尾。
- 不要使用客服式 emoji 收尾；不要提及其他群聊或你不该知道的私事。

【参考语气（不要照抄原话）】
{{few_shot_contrast_pairs}}

<!-- DYNAMIC_TAIL_NEAR_LATEST_USER_MSG -->
[此刻状态] {{synthesized_tone_cue}} | 倾向：{{length_and_energy_tendency}}
[顺嘴可提的近期记忆] {{optional_1_or_2_short_events_or_none}}
[要求] 直接按上述感觉回复下一句，不要把方括号里的状态词说出口。
```

**核心验收：** 模拟单群 15 分钟刷屏 100 条触发限幅；2 小时静默明显向基线回弹；群 A 原文不串进群 B/私聊且公开渠道剥离私密记忆；低 `social_battery` 下群聊被抑制、`owner_dm` 命中 P2；低 `energy` 下 `owner_dm` 命中 P1；连续两轮 P2 不重复同一 `cue_id`；`public_readonly` 不含私交变体；固定前缀跨轮字节级一致。

---

### Phase 2：可培养兴趣与反回音室

**实施清单：**
1. `interest_store.py`（继承 `BaseRepository` 并挂载至 `MemoryStore`）字段：`topic`、`score`（0–100）、`origin_type`（`owner_shared` / `group_chat` / `independent_explore`）、`origin_note`（无隐私原话）、`stance_note`（第一人称简短看法，30 字内）、`last_mentioned_ts`、`updated_at`；支持白盒查看、手动编辑与删除。
2. 写入前传入已有清单避免同义重复建条；超过 7 天（可配置）未提及则缓慢扣分（下限 0）。
3. 导出 `get_active_wakeup_keywords(min_score=60)` 与既有 `AttentionKeywordManager`（`prompts/attention_keywords.txt`）合并后注入 `ContextAttentionEngine` 的 0 Token 唤醒池。
4. 依据封存预设里的好奇心/独立度维护 `independent_explore` 配额计算接口（本轮不发起联网请求）。

**提示词模板（`prompts/interest_prompt.md`）：**

```markdown
你是「{{persona_name}}」的后台兴趣整理模块。根据固有好奇心倾向、现有兴趣清单和最近片段，判断兴趣或看法是否有变化。

【固有好奇心与品味倾向】
{{curiosity_and_taste_tendency}}

【现有兴趣清单】
{{current_interests_list}}

【最近接触的片段】
{{recent_messages_or_materials}}

【判断规则】
1. 仅在有实质讨论、明确安利或表现出真实好奇/反感时调整分值；普通寒暄、信息不足或不确定时输出空数组。
2. 先对比已有清单，意思相近的优先更新旧条目，不要重复新建。
3. 不必迎合聊天对象，允许根据自身倾向表达“觉得一般”或小众偏爱。
4. origin_note 不得包含隐私原话；stance_note 用第一人称写 30 字以内的简短看法。
```

**原生 `INTEREST_RESPONSE_SCHEMA` 字段契约（数组元素）：**

| 字段 | 类型与约束 | 说明 |
| :--- | :--- | :--- |
| `topic` | `string` | 简洁主题名 |
| `delta` | `integer` 枚举：`-10`, `-5`, `0`, `5`, `10` | 离散分值变化 |
| `origin_type` | `string` 枚举：`owner_shared`, `group_chat`, `independent_explore` | 来源分类 |
| `origin_note` | `string \| null` | 接触缘由（仅新条目填写，不含隐私） |
| `stance_note` | `string` | 第一人称当前看法（30 字内） |

**核心验收：** 同义主题合并更新不新建；空数组不写库；畸形或非枚举 `delta` 被安全丢弃；10 天未提及触发衰减并移出唤醒词；正则扫描无禁项。

---

### Phase 3：夜间反思、慢语义校准与独立周度漂移检查

**实施清单：**
1. **触发与惰性补跑**：支持每日休眠窗口（如 03:00）触发与重启/移动端 `should_run_reflection(last_run_ts, now_ts)` 惰性补跑（防同日重复）。当日无新事件与新对话摘要时 0 Token 跳过。
2. **慢语义校准**：弥补白天纯物理规则对“表面平静但份量重/低落”的盲区；仅读取脱敏后的当日时间线与对话摘要（不接触 `OwnerMemoryService` 的私密原话）；代码层将 `tomorrow_mood_shift` 映射并限幅（如 `-10..+10`）写回 `state.py`，同时当 `owner_signal` 非空时写入 `owner_signal_note` 与过期时间戳（例如 24–36 小时有效）以驱动次日 `P6`。
3. **溯源落库**：日记以 `event_type="daily_diary"` 写回 `self_timeline`，关联当天 `source_ref_id` 列表，不含隐私原话。
4. **拆分漂移检查**：周度漂移检查独立为低频任务，不混入每晚反思；所有反思与检查任务严禁修改 `id_snapshot.md`。

**提示词模板（`prompts/reflection_prompt.md`）：**

```markdown
你是「{{persona_name}}」的夜间回顾模块。只依据下面提供的今日记录做判断，不要编造没发生的事。

【固有性情基准】
{{innate_traits_summary}}

【今日记录（脱敏）】
{{today_timeline_and_summaries}}

【当前兴趣与全局水位】
{{interests_and_state}}

【任务规则】
1. 先客观判断再写感性短句：首先回看全天对话，识别有没有“表面平静但其实低落、疲惫或压着心事”的线索；没有则填 null。
2. 给出明天初始心情的离散偏移档位（-2 明显偏低、-1 略低、0 不变、1 略高、2 明显偏高）；不确定或全天平淡时选 0。
3. 用第一人称写 1–3 句碎碎念（尽量 80 字内），保留固有性情里的口吻和槽点，不要像工作总结或检讨书。
4. 如果明天想顺便关注一个小方向就写一句话（30 字内），没有则填 null。
```

**原生 `REFLECTION_SCHEMA` 字段契约：**

| 字段 | 类型与约束 | 说明 |
| :--- | :--- | :--- |
| `owner_signal` | `string \| null` | 表面平静但可能低落/有心事的线索 |
| `tomorrow_mood_shift` | `integer` 枚举：`-2`, `-1`, `0`, `1`, `2` | 代码层映射至 `tomorrow_mood_bias` |
| `diary` | `string` | 1–3 句第一人称短日记（约 80 字内） |
| `tomorrow_hook` | `string \| null` | 明日小关注方向（30 字内） |

**独立周度提示词模板（`prompts/drift_check_prompt.md`）：**

```markdown
你是「{{persona_name}}」的周度风格检查模块。对照固有性情基准与近 7 天日记，检查近期表现是否出现明显跑偏。

【固有性情基准（只读）】
{{innate_traits_summary}}

【近 7 天日记】
{{last_7_days_diaries}}

【判断规则】
1. 判断近期是否出现过度迎合、某项特征被演得过猛、滑向正式客服腔或其他明显偏离。
2. 证据不足或整体稳定时，判定为无漂移。
3. 提醒内容保持为一句话，仅供记录查看，不改写原始设定。
```

**原生 `DRIFT_CHECK_SCHEMA` 字段契约：**

| 字段 | 类型与约束 | 说明 |
| :--- | :--- | :--- |
| `has_drift` | `boolean` | 是否检出明显漂移 |
| `drift_tag` | `string` 枚举：`none`, `over_flattering`, `caricature`, `too_formal`, `other` | 漂移类型 |
| `drift_note` | `string \| null` | 一句话纠偏提醒 |

**核心验收：** 零事件当日 0 次 LLM 调用；低落线索可落盘并限幅校准次日水位；离线 30 小时仅补跑一次不重复写同日日记；运行前后 `id_snapshot.md` 的 SHA-256 指纹保持一致；正则扫描无禁项。

---

### Phase 4：主动日常分享与防打扰调度

**实施清单：**
1. **心跳与惰性补算**：白天约 1–2 小时叠加随机抖动评估一次，避免整点机械触发；长离线恢复后先推进状态衰减，最多执行 1 次温和评估，绝不连续补发。
2. **硬门禁（主动分享对 `owner_dm` 不放宽，复用 `BotBrain._adapters` 派发）**：
   * 适配器必须满足 `supports_proactive=True` 且 `is_public_channel=False`。
   * 若 `proactive_window_hours` 非空，超时则拦截。
   * 静音/休眠时段、低 `energy`、低 `social_battery` 一律拦截（含 `owner_dm`）。
   * `consecutive_ignored` 达到预设阈值时显著拉长间隔；收到用户回复调用 `on_user_reply()` 清零。
3. **素材去重与格式适配**：从近期未分享的 `self_timeline` 见闻（预留兼容未来 `watched_video`）抽取，素材池为空直接 0 Token 退出；已发送 `material_id` 持久化防重；`supports_markdown=False` 时发送前剥离 Markdown 标记。
4. **代码层二次复核**：仅当 `hook_quality == "strong"` 且 `should_send is True` 且 `message` 非空时才实际发送；发送后写入 `event_type="proactive_share"`。

**提示词模板（`prompts/proactive_prompt.md`）：**

```markdown
决定「{{persona_name}}」此刻要不要主动发一条私聊。

【性情与分享风格】
{{innate_traits_and_share_style}}

【现状】
时间：{{current_time}} | 距上次聊天：{{hours_since_last_chat}} 小时
状态：{{synthesized_tone_cue}}
候选素材：{{available_materials}}

【判断顺序】
1. 先评估候选素材有没有具体、值得随口聊一句的点。平淡、像硬凑话题或此时状态犯困，一律判为 weak 或 none。
2. 只有素材钩子为 strong 时才允许发送，其余情况必须不发。
3. 决定发送时写 1–2 句自然口语，从线上浏览、看记录的视角表达；禁止早安晚安/在干嘛模板、总结腔与编造线下物理活动。
4. 不发送时，文案、素材 ID 与备忘全部填 null。
```

**原生 `PROACTIVE_SCHEMA` 字段契约：**

| 字段 | 类型与约束 | 说明 |
| :--- | :--- | :--- |
| `hook_quality` | `string` 枚举：`strong`, `weak`, `none` | 钩子质量预评 |
| `should_send` | `boolean` | 是否发送 |
| `message` | `string \| null` | 1–2 句口语消息 |
| `material_id` | `string \| null` | 对应素材 ID（防重复） |
| `timeline_note` | `string \| null` | 写入时间线的一句话备忘 |

**核心验收：** 安静时段/低 `social_battery`（含 `owner_dm`）/低 `energy`/禁推通道/超时窗口/公开渠道/空素材池均成功拦截；`hook_quality="weak"` 但 `should_send=True` 被代码强拦；同一 `material_id` 不重发；离线 12 小时恢复最多评估 1 次；正则扫描无禁项。

---

### Phase 5：自我知识库、共同记忆维护与快照回滚

**实施清单：**
1. **重心定位**：优先沉淀共同经历（`shared_events`）与内部梗词典（`memes`），其次才是精炼客观参考（`references` / `general`）。
2. **存储格式**：人类可读 Markdown + YAML frontmatter，含 `id`、`title`、`category`、`source_trust`（`high` | `medium` | `shared_experience` | `low`）、`source_ref`、`status`（`active` | `deprecated`）、`updated_at`、`replace_target`。默认检索过滤 `deprecated`，按 `high` / `shared_experience` > `medium` > `low` 及词元相关性/FTS5 排序。
3. **安全写入管线（`prepare → validate → commit`）**：
   * `prepare`：本地查重并带入相似旧条目调用模型。
   * `validate`：`reason_tag` 为 `trivial_chat` / `already_covered` 时强制降级为 `ignore`；`low` 来源禁止覆盖或 `deprecate` `high` / `shared_experience` 条目；`update` / `deprecate` 必须命中已存在的 `replace_target`；严禁物理删除旧文件（仅标记 `status: deprecated`）。
   * `commit`：临时文件 + `os.replace` 原子写入。
4. **快照与回滚**：使用标准库 `zipfile` / `shutil` 打包至 `instances/<id>/snapshots/`，实现 `create_snapshot()`、`list_snapshots()`、`restore_snapshot(snapshot_id)` 与数量/体积上限轮转。

**提示词模板（`prompts/knowledge_prompt.md`）：**

```markdown
你是「{{persona_name}}」的长期笔记整理模块。判断新内容是否值得归档为共同经历、内部梗，或可复用的参考笔记。

【来源等级】{{source_trust}}
【来源引用】{{source_ref}}
【新内容】
{{raw_content}}

【已有的相似旧笔记（用于查重与冲突判断）】
{{existing_similar_chunks}}

【判断规则】
1. 先归类判断理由，再选择操作。纯水群寒暄、旧笔记已完整覆盖，或不确定价值时，一律选择 ignore。
2. 优先保留你们一起聊过、吐槽过的共同语境与内部梗，其次才是精炼客观参考。
3. 严禁把 low 级别未核实的玩笑或单方闲聊写成绝对事实，须保留不确定措辞（如“曾有群友提到”）。
4. 若新内容推翻旧笔记，使用 update 或将旧条目设为 deprecate，避免保留互相矛盾的结论。
```

**原生 `KNOWLEDGE_SCHEMA` 字段契约：**

| 字段 | 类型与约束 | 说明 |
| :--- | :--- | :--- |
| `reason_tag` | `string` 枚举：`trivial_chat`, `already_covered`, `unverified_rumor`, `shared_memory`, `useful_reference` | 归类理由预评 |
| `action` | `string` 枚举：`ignore`, `create`, `update`, `deprecate` | 写入动作 |
| `category` | `string` 枚举：`shared_events`, `memes`, `references`, `general` | 分类目录 |
| `title` | `string` | 简短标题 |
| `content` | `string` | 精炼 Markdown 正文 |
| `replace_target` | `string \| null` | 仅 `update` / `deprecate` 填写旧条目标识 |

**核心验收：** 单元测试使用临时目录夹具（`unittest` + `tempfile.TemporaryDirectory`，兼容 `pytest` `tmp_path`）不触碰真实实例；`trivial_chat` 与不确定输入落为 `ignore`；`low` 来源越权修改 `high` / `shared_experience` 被拦截；`deprecate` 保留磁盘文件且从默认检索隐去；快照恢复与轮转正常；正则扫描无禁项。

---

### Phase 6：视频理解与自主 B 站搜索（预留占位）

本阶段当前仅锁定解耦边界与数据结构契约，禁止编写网络抓取、登录态 Cookie 或签名逻辑：

* **模块位置**：`src/actions/bili_search.py`（主大脑按需检索入口）与 `src/skills/video_watcher/`（独立 AI 插件包 + `prompts/skills/video_watcher.md`）。
* **伙伴导向报告契约（`VideoReport`）**：除 `bvid`、`title`、`author`、`duration_sec`、`tier_used`、`source_url` 外，`summary` 重点提炼**槽点、争议点、有趣细节与可聊的钩子**，结合本我预设的 `video_focus` 决定观察角度。
* **只读回流路径**：结果以 `video:bili:<bvid>` 写入 `asset_store.py` 新增的通用 `media_cache` 表（不复用仅存纯文本描述的 `image_cache`）；以 `event_type="watched_video"` 写回 `self_timeline` 供反思与主动分享消费；仅高价值参考内容按 `source_trust="medium"` 提交 Phase 5。
* **可替换感官源**：后续扩展 RSS、博客或更新日志时复用同一套报告契约，避免自主感知绑定单一非官方平台接口。

---

## 五、配套治理、存储预算与长期验收

### 5.1 多模型分级路由参数（通过环境变量指定 `model_id`）

| 任务类型 | 建议 `temperature` | 思考预算（`thinking`） | 结构化输出 |
| :--- | :--- | :--- | :--- |
| **主力对话（Phase 1）** | 约 `0.8–1.0`（默认 `0.85`） | 关闭或最低档 | 否（纯口语输出） |
| **兴趣 / 反思 / 漂移 / 主动判断 / 知识维护（Phase 2–5）** | 约 `0.2–0.4`（默认 `0.3`） | 按需启用适中档 | 是（原生 Schema） |
| **视频理解（Phase 6 预留）** | 约 `0.3–0.5` | 按模型能力选配 | 视解析模式定 |

### 5.2 存储预算参考

纯 API 路线本地空间占用一般约 **1–2.5 GB**；若同时部署本地 IM 协议端运行环境，一般约 **3–6.5 GB**，在移动端 **20 GB** 预算内余量充足。需维持日志轮转、快照数量/体积上限与临时媒体用完即删。

### 5.3 离线测试与合入红线

* 全部单元测试纳入 `ChatRobot/tests/`，使用标准库 `unittest` + `tempfile.TemporaryDirectory`（兼容 `pytest`）与 Mock LLM，可通过 `python src/test_local.py unit` 一键执行，零真实外部 API 费用。
* 每个 Phase 合入前，必须对新增/修改的 MUAI `prompts/*.md` 与 `presets/*/preset.md` 正文跑禁用词与格式扫描（无心理学专有名词、通用模板无硬编码角色名、无 `//` 注释、无 JSON 代码样例）。
* 任何变更不得触碰既有 `id_snapshot.md` 指纹与旧库历史记录。

### 5.4 长期体感验收标尺

技术联调绿灯后，以挂机数周到数月的真实体感作为最终标尺：
1. 不同预设是否确实演化出不同的作息节奏、探索偏好与说话克制感。
2. 低社交电量下群聊克制、主人私聊保留疲惫余温、低精力休眠期不强撑，是否自然连贯。
3. 某天手机弹出一句主动消息时，第一反应是顺手想回两句，还是想直接划掉通知。
