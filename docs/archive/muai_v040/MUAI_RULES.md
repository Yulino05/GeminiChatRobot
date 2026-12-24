# MUAI改造硬约束

## 架构与依赖边界
- 保持纯 Python（3.9+）+ SQLite + Markdown 热更新；允许引入轻量纯 Python 依赖 `PyYAML>=6.0` 解析预设与笔记 frontmatter；禁止新增 PyTorch、向量数据库、ORM 重框架、重型 Web 框架或 `pickle` 序列化。
- 禁止硬编码具体模型版本号，模型 ID、`temperature` 与 `thinking` 档位统一由配置/环境变量驱动（复用 `ChatRobot/src/core/config.py` 热重载）。
- 遵循仓库既有 `ChatRobot/` 目录结构；除明确要求外，不要改动无关模块或现有适配器的收发流程，且未启用 `ACTIVE_INSTANCE_ID` 时保持对 v0.3.1 单实例模式的向后兼容。

## 提示词与心理分层规范
- 严禁在任何 MUAI 运行期 Prompt 正文或 `preset.md` 正文中出现“本我 / 自我 / 超我 / Id / Ego / Superego”术语。
- 通用框架模板（`ChatRobot/prompts/*.md`）严禁硬编码特定角色名，统一使用 `{{persona_name}}`；角色预设（`ChatRobot/presets/*/preset.md`）仅在 YAML frontmatter 中声明 `display_name` / `aliases`，正文不重复写“你是「XXX」”或硬编码其他旧角色名。
- 固定前缀（`system_instruction`）中禁止混入当前时间、实时心情/精力数值或最近时间线。
- 新增 MUAI 后台结构化输出一律使用原生 Schema；所有 MUAI Prompt 模板与 `preset.md` 正文禁止保留 JSON 格式样例与 `//` 注释。
- 动态态势短句控制在 40 字内（念头 + 掣肘 + 收束），禁止出现数字分值或“不要像客服”类硬禁令。

## 状态、数据与安全红线
- 全局仅维护一份状态，严格执行单群时间窗限幅、只共享水位不透传跨会话诱因、公开渠道物理剥离私密/主人记忆；显式斜杠/管理指令（如 `/帮助`、`/状态`、`/静音`）不受低精力/休眠静默拦截。
- 低 `social_battery` 仅对主人私聊被动回复放宽（保留疲惫余温）；低 `energy`/休眠期与主动分享路径一律不放宽。
- 数据库改动必须接入 `ChatRobot/src/core/memory/` 并向后兼容、幂等迁移；严禁删除/覆盖已有数据或修改已封存实例的 `id_snapshot.md`。
- Phase 6（`bili_search.py` 与 `video_watcher/`）本轮只建接口占位与数据结构，禁止写抓取、登录态或 WBI 逻辑。
- 单元测试纳入 `ChatRobot/tests/`（`unittest` + `tempfile.TemporaryDirectory`，兼容 `pytest`），全程使用 Mock LLM，禁止发起真实外部 API 调用。
