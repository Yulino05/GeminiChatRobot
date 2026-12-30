# v0.7.0 已知限制

1. B 站真实账号观察仍未完成。真实 `active` 发布、真实 412 响应、跨重启熔断和真实发送去重仍受账号条件限制，离线 Mock 证据不能替代实机证据。
2. `sleep_consolidation` 当前只在产生状态变化时写日志。空结果批次没有独立审计标记，因此运行日志可以证明调度进入该阶段，但不能单凭日志重放空结果报告。
3. ~~QQ 主动分享没有 B 站 `outbound_intents` 同等的发送后崩溃幂等窗口。~~（2026-12-30 已于发布前接入 `outbound_intents` 预占与启动 `pending -> aborted` 恢复：明确发送失败标记 `failed` 仍保留 P0-1 重试能力，发送后崩溃重启不重发，且零 schema 变更。）
4. ~~全量 Mypy 的既存仓库问题仍需单独处理。~~（2026-12-30 已于发布前修复 `src/core/llm_providers/gemini.py` 与 `src/core/persona/lifecycle.py`，全仓 `python -m mypy src` 112 个源文件 0 错误通过。）

