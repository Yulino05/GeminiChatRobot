# AGENTS.md — MUAI 架构地图与开发硬契约

> 所有参与本仓库开发/审查的 Agent 在修改代码前必须先阅读本文档，严格遵守以下分层边界与跨模块契约。

## 1. 目录与四层解耦边界

```text
ChatRobot/
├── personas/              # 纯声明式角色预设蓝图（personas/<name>/persona.md：YAML 旋钮 + 行为习惯 + 可选 P1-P7 覆盖池）
├── instances/<id>/        # 运行期实例数据（只读 id_snapshot.md + memory.db + knowledge/auto_learned/）
├── prompts/               # 通用提示词与词典模板（热加载；严禁硬编码心理学术语、// 注释与手写 JSON 样例）
├── stickers/              # 表情包情绪分桶图库（14 日常桶 + `_` 前缀 0 Token 规则触发桶，支持 `low_` 0.25x 降权）
├── tools/                 # 离线/运维 CLI（bili_login.py / reseal_persona.py / dev_cli.py）
├── logs/                  # 三分流日志（bot.log 7天主业务 / error.log 14天告警 / http.log 3天网络；单测隔离不落盘）
└── src/
    ├── core/              # 核心大脑与领域层（严禁直接 import integrations/* 或具体平台适配器）
    │   ├── brain.py           # 主装配器与入站分发（仅依赖 core/protocol.py 抽象契约）
    │   ├── learning_scheduler.py # 长期学习、watched_video 闭环、自主探索与主动陪伴调度器
    │   ├── trigger_policy.py  # 群聊门控、物理信号、触发仲裁与自省/主人记忆上下文拼装
    │   ├── reply_pipeline.py  # 连发聚合、上下文筛选、模型生成与多气泡派发管线
    │   ├── commands/          # 斜杠指令路由包（handler / memory_cmds / admin_cmds / bili_cmds，公开渠道一律跳过）
    │   ├── config.py          # 热重载配置 + update_env_key() 原子写回
    │   ├── listening_window.py# 群聊动态监听窗口（0 Token，仅作用于非公开群聊）
    │   ├── persona/           # MUAI 单一生命体：state.py / cue_renderer.py / interests.py / reflection.py / lifecycle.py
    │   ├── memory/            # SQLite 持久化（instances/<id>/memory.db，文件名保持与代码一致）
    │   └── knowledge/         # 外部领域知识库与自我知识库（两者职责隔离）
    ├── adapters/
    │   ├── common/            # Layer 0：100% 平台无关外设基础设施（凭证/限流/熔断/去重/清洗/轮询）
    │   ├── napcat.py          # Layer 2：QQ OneBot v11 适配器胶水层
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
4. **预设快照与提示词规范**：
   - 封存后的 `instances/<id>/id_snapshot.md` 为只读 SHA-256 校验快照，任何后台任务（含反思/漂移检查）严禁改写；修订 `personas/<name>/persona.md` 后统一使用 `python tools/reseal_persona.py` 无损重封存；YAML 解析仅允许 `yaml.safe_load()`。
   - 主对话严格执行**动静分离**：固定前缀（`system_instruction`）严禁混入当前时间、实时水位、时间线或反重复提示，以维持前缀缓存命中；动态态势短句（≤45 字，无数字分值与硬禁令）与 0 Token 起手词/句尾避重仅放于尾部。
   - 后台结构化输出统一走原生 Structured Outputs Schema；公共提示词模板与预设正文严禁出现「本我/自我/超我/Id/Ego/Superego」术语、`//` 注释或手写 JSON 样例。
5. **`media_cache` 键名契约**：
   - B 站视频客观摘要键固定为 `video:bili:<bvid>`（`VideoReport.cache_key`）；
   - 时间线 `watched_video` 的 `source_ref_id` 直接存 `report.cache_key`（已含 `video:bili:` 前缀），读取方严禁重复拼接前缀。
6. **公开渠道物理隔离（`AdapterCapabilities.is_public_channel=True`）**：
   - `BotBrain` 必须跳过斜杠指令、群聊动作（复读/表情包）、AI 工具与拆气泡；
   - 严禁注入 `owner_memory_context` 与私密自省线索；态势短句仅限 `P3 / P5 / P7` 中性池；禁止主动发评。
7. **全局单一状态机与边界不对称**：
   - `mood`、`energy`、`social_battery`、`satiety` 统一由 `core/persona/state.py` 的 `StateEngine` 管理（`global_state id=1`）；后台判断精力/休眠前，必须先调用 `state_engine.advance_time(..., update_last_active=False)` 结算自然恢复。
   - 低 `social_battery` 仅对主人私聊被动回复放宽（P2）；低 `energy`/休眠期（P1）及主动分享路径一律不放宽；显式斜杠指令走确定性路由不受休眠拦截，但群聊 `/状态` 须隐藏 `owner_signal_note` 等私密字段。
   - `owner_signal_note` 仅在主人私聊触发 P6，原文不得注入动态尾部，过期后惰性清除。
8. **视频理解两段式**：
   - 阶段一（`video_watcher/reader.py`）使用**无角色人设的中立提示词**生成客观 `VideoReport` 存入 `media_cache`；阶段二再交 `BotBrain` 主观表达；
   - `watched_video` 主动分享硬锁定仅向主人私聊（当前为 `qq:dm:<OWNER_ID>`）发送「简短推荐语 + 视频直链」。
9. **模型分级与失败静默降级**：
   - 严禁在源码中硬编码具体模型版本号，统一由 `.env` 配置驱动；主对话与夜间反思（`reflection_model`）走 `GEMINI_MODEL`，高频静默识图、群聊兴趣/笔记、视频客观汇总走 `GEMINI_BG_MODEL`。
   - 推理与温度分流：后台静默识图（`describe_images`）固定使用极简思考（`minimal`）；日常聊天优先低推理（`low`）+ 偏高温度；夜间反思与后台归档整理按需使用中等推理（`medium`）+ 低温。
   - 后台 LLM 调用统一接入 `LLMErrorReporter` 静默降级；调用失败严禁脏写业务状态（不推进退避计数、不标记素材已分享、不标记当日反思已完成）。

## 3. 测试、安全与提交规范

- **运行与测试命令**（在 `ChatRobot/` 目录下）：`python -m unittest discover -s tests -v`（必须 100% 离线，零真实网络/LLM 调用）。
- **数据库与 Windows 兼容**：迁移/备份 SQLite 必须使用 `sqlite3.Connection.backup()`（禁止在可能存在 WAL 时裸拷贝）；测试清理含只读 `id_snapshot.md` 的临时目录前须先恢复写权限。
- **串联测试优先**：跨模块衔接处只 Mock 外部 HTTP 与 Gemini API，内部模块（SQLite / `StateEngine` / `VideoWatcherReader` / `BotBrain`）用真实 `tempfile.TemporaryDirectory` 串联验证。
- **敏感信息零泄漏**：严禁将真实 QQ 号、群号、B 站 UID、API Key、Cookie（`ChatRobot/.env`、`runtime/bili_credentials.json`）写入源码、测试或公开文档。
- **变更边界**：未获用户明确指令前，不修改 `docs/UPDATELOG.md` 版本号、不执行 `git commit/push`、不改写用户本地 `ChatRobot/.env`、不直接修改已封存实例的 `id_snapshot.md`。
