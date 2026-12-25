# AGENTS.md — GeminiChatRobot 架构地图与开发硬契约

> 所有参与本仓库开发/审查的 Agent 在修改代码前必须先阅读本文档，严格遵守以下分层边界与跨模块契约。

## 1. 目录与四层解耦边界

```text
ChatRobot/src/
├── core/                  # 核心大脑与领域层（严禁直接 import integrations/* 或具体平台适配器）
│   ├── brain.py           # 主装配器与入站分发（仅依赖 core/protocol.py 抽象契约）
│   ├── learning_scheduler.py # 长期学习、watched_video 闭环、自主刷 B 站与主动陪伴调度器
│   ├── trigger_policy.py  # 群聊门控、物理信号、触发仲裁与自省/主人记忆上下文拼装
│   ├── reply_pipeline.py  # 连发聚合、上下文筛选、模型生成与多气泡派发管线
│   ├── commands/          # 斜杠指令路由包（handler / memory_cmds / admin_cmds / bili_cmds，公开渠道一律跳过）
│   ├── config.py          # 热重载配置 + update_env_key() 原子写回
│   ├── listening_window.py# 群聊动态监听窗口（0 Token，仅作用于非公开群聊）
│   ├── persona/           # MUAI 单一生命体：state.py / cue_renderer.py / interests.py / reflection.py / lifecycle.py
│   ├── memory/            # SQLite 持久化（instances/<id>/memory.db）
│   └── knowledge/         # 外部领域知识库与自我知识库
├── adapters/
│   ├── common/            # Layer 0：100% 平台无关外设基础设施（凭证/限流/熔断/去重/清洗/轮询）
│   ├── napcat.py          # QQ OneBot v11 适配器
│   └── bilibili/          # B 站评论区适配器（极薄胶水层，组合 common + integrations/bilibili）
├── integrations/          # Layer 1：第三方平台纯协议层（不依赖 core/brain）
├── skills/                # Layer 3：跨平台技能（video_watcher / star_citizen_guide）
└── actions/               # 确定性动作与 Function Calling 工具（feed_bot / bili_search 等）
```

## 2. 跨模块硬契约（防踩坑红线）

1. **防循环导入**：`adapters/__init__.py` 必须保持 `__getattr__` 懒加载；`adapters/common/` 严禁出现任何平台专属字段、错误码或 `core.brain` 导入。
2. **适配器必须立即注册**：任何新 `PlatformAdapter` 必须在 `__init__` 末尾调用 `brain.register_adapter(self)`，不得等到收到第一条消息才注册。
3. **统一命名空间 ID**（见 `core/identifiers.py`）：
   - 群聊/频道：`{platform}:group:{raw_id}`；私聊：`{platform}:dm:{raw_id}`；用户：`{platform}:user:{raw_id}`。
4. **`media_cache` 键名契约**：
   - B 站视频客观摘要键固定为 `video:bili:<bvid>`（`VideoReport.cache_key`）；
   - 时间线 `watched_video` 的 `source_ref_id` 直接存 `report.cache_key`（已含 `video:bili:` 前缀），读取方严禁重复拼接前缀。
5. **公开渠道物理隔离（`AdapterCapabilities.is_public_channel=True`）**：
   - `BotBrain` 必须跳过斜杠指令、群聊动作（复读/表情包）、AI 工具与拆气泡；
   - 严禁注入 `owner_memory_context` 与私密自省线索；态势短句仅限 `P3 / P5 / P7` 中性池；禁止主动发评。
6. **全局单一状态机**：
   - `mood`、`energy`、`social_battery`、`satiety` 统一由 `core/persona/state.py` 的 `StateEngine` 管理（`global_state id=1`）；
   - 后台任务判断精力/休眠前，必须先调用 `state_engine.advance_time(..., update_last_active=False)` 结算自然恢复。
7. **视频理解两段式**：
   - 阶段一（`video_watcher/reader.py`）使用**无猫娘人设的中立提示词**生成客观 `VideoReport` 存入 `media_cache`；阶段二再交 `BotBrain` 主观表达；
   - `watched_video` 主动分享硬锁定仅向 `qq:dm:<OWNER_ID>` 发送「简短推荐语 + 视频直链」。
8. **模型分级**：
   - 主对话与夜间反思（`reflection_model`）走 `GEMINI_MODEL`；高频静默识图、群聊兴趣/笔记、视频客观汇总走 `GEMINI_BG_MODEL`。

## 3. 测试、安全与提交规范

- **测试命令**（在 `ChatRobot/` 目录下）：`python -m unittest discover -s tests -v`（必须 100% 离线，零真实网络/LLM 调用）。
- **串联测试优先**：跨模块衔接处只 Mock 外部 HTTP 与 Gemini API，内部模块（SQLite / `StateEngine` / `VideoWatcherReader` / `BotBrain`）用真实临时目录串联验证。
- **敏感信息零泄漏**：严禁将真实 QQ 号、群号、B 站 UID、API Key、Cookie（`ChatRobot/.env`、`runtime/bili_credentials.json`）写入源码、测试或公开文档。
- **变更边界**：未获用户明确指令前，不修改 `docs/UPDATELOG.md` 版本号、不执行 `git commit/push`、不改写用户本地 `ChatRobot/.env`。
