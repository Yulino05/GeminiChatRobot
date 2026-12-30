# v0.7.0（Soma / 灵枢）发布留证总报告

> 对应数据库 schema：`v8`（无 schema 变更）｜基线提交：`ccbb53d5d153927c639798f7b7bda505b7e5b97b`｜发布收口日期：2026-12-30  
> 本报告由原 `docs/release/v0.7.0/` 下 7 份分散留证文件合并精简而成，完整保留离线验收、回归门禁、迁移演练、离线回放、观察特批、B 站书面例外与已知限制。

---

## 1. 统一离线验收与静态检查

- **验收命令**：`python tools/verify_offline.py`（退出码 `0`）
- **汇总输出**：`[SUMMARY] PASS=4 FAIL=0 SKIPPED=0 NOT_INSTALLED=0 RESULT=PASSED`
  - `ruff`：通过
  - `ruff format`：24 文件通过
  - `mypy`：增量 25 文件通过；全仓 `python -m mypy src` 112 个源文件 **0 错误**（发布前已修复 `src/core/llm_providers/gemini.py` 与 `src/core/persona/lifecycle.py` 2 处既存类型不匹配）
  - `offline unittest`：**475 项通过**，0 跳过（基线 472 → Phase 3/4 新增并发与汇总测试后 478 → Phase 2 退役 4 项 `legacy` 专属用例后 474 → 发布前新增 QQ 主动分享 `outbound_intents` 崩溃防重发单测后 475）

---

## 2. 离线评测回放（`eval_replay.py --dry-run`）

- **命令**：`python tools/eval_replay.py --dry-run`（退出码 `0`，报告 `eval_replay_20261230_204847_126574_dry_run.md`）
- 严格区分纯文本字符数与整包 JSON 字符数，未做 `chars // 4` 估算：
  - `Exp-0`：`system=1113`, `contents=2976`, `tools=0`, `JSON_chars=5555`
  - `Exp-1`：`system=1113`, `contents=2976`, `tools=0`, `JSON_chars=5555`
  - `Exp-2`：`system=1260`, `contents=2976`, `tools=0`, `JSON_chars=5702`
  - `Exp-3`：`system=1253`, `contents=2171`, `tools=0`, `JSON_chars=4996`
  - `Exp-4`：`system=1218`, `contents=1836`, `tools=1038`, `JSON_chars=7197`
  - `Exp-5`：`system=1218`, `contents=1836`, `tools=1038`, `JSON_chars=7218`

---

## 3. 回归门禁矩阵（12/12 PASS）

所有测试均在临时目录离线执行，未连接真实网络、LLM、WebSocket 或生产数据库：

| 门禁 | 覆盖用例 | 结果 |
| --- | --- | --- |
| 主动分享发送失败零脏写（P0-1） | `main_process.test_reflection_and_lifecycle.TestReflectionAndLifecycle.test_proactive_share_send_failure_does_not_dirty_state_and_allows_retry` | PASS |
| QQ 主动分享发送后崩溃防重发且保留失败重试 | `main_process.test_reflection_and_lifecycle.TestReflectionAndLifecycle.test_proactive_share_outbound_intent_prevents_crash_duplicate_while_preserving_retry` | PASS |
| B 站审批发送后、标记前崩溃不重发 | `modules.test_bili_risk_kernel.TestBiliPublicRiskKernelPhase5.test_crash_after_post_before_mark_sent_aborts_on_restart_and_never_reposts` | PASS |
| 审批重复点击同一 ID 最多发送一次 | `modules.test_bili_approval.TestBiliManualApprovalPhase5.test_admin_commands_list_approve_once_reject_and_permission_guard` | PASS |
| 出站意图幂等预占 | `modules.test_runtime_state_store.TestRuntimeStateStore.test_outbound_intents_idempotent_claim_rejects_all_existing_statuses` | PASS |
| 412 熔断跨重启仍拦截 | `modules.test_risk_reducer.TestRiskReducer.test_412_risk_blocked_trips_immediately_and_persists_across_simulated_restart` | PASS |
| 公域风控跨重启闭环 | `modules.test_bili_risk_kernel.TestBiliPublicRiskKernelPhase5.test_e2e_public_risk_kernel_active_closed_loop_across_restarts` | PASS |
| 实弹缺少运行态仓库 fail-closed（P1-6） | `modules.test_bili_risk_kernel.TestBiliPublicRiskKernelPhase5.test_active_mode_live_without_runtime_state_repo_fails_closed` | PASS |
| 公域记忆召回零私域查询（P1-1） | `modules.test_memory_recall.TestMemoryRecallAction.test_public_channel_context_is_fail_closed_with_zero_queries` | PASS |
| P1-5 主链路与巩固并发写入 | `main_process.test_sleep_consolidation_concurrency.TestSleepConsolidationConcurrency.test_main_chain_writes_while_batch_waits_after_commit` | PASS |
| P1-5 首条/中段/末条中断续跑幂等 | `main_process.test_sleep_consolidation_concurrency.TestSleepConsolidationConcurrency.test_interrupted_batches_resume_to_same_state` | PASS |
| P1-5 墓碑候选不复活 | `main_process.test_sleep_consolidation_concurrency.TestSleepConsolidationConcurrency.test_tombstoned_candidate_cannot_reappear_after_interruption` | PASS |

---

## 4. 数据库迁移演练（6/6 PASS）

未修改 `src/core/memory/migrations.py`，全程使用临时目录与 `sqlite3.Connection.backup()`，未触碰生产数据库：

| 演练 | 覆盖用例 | 结果 |
| --- | --- | --- |
| v5 → v8 升级、备份与恢复 | `modules.test_migrations.TestIncrementalMigrations.test_v060_v5_sample_db_upgrades_to_v8_with_backup_matches_fresh_v8_and_restores_to_v5` | PASS |
| v6 → v8 升级、mood 回填、备份与恢复 | `modules.test_migrations.TestIncrementalMigrations.test_v062_v6_sample_db_upgrades_to_v8_backfills_mood_idempotently_and_restores_to_v6` | PASS |
| v7 → v8 升级、约束、备份与恢复 | `modules.test_migrations.TestIncrementalMigrations.test_v063_v7_sample_db_upgrades_to_v8_with_backup_checks_constraints_and_restores_to_v7` | PASS |
| 高于代码版本拒绝启动 | `modules.test_migrations.TestIncrementalMigrations.test_higher_schema_version_than_code_is_rejected_on_startup` | PASS |
| 迁移失败回滚与备份恢复 | `modules.test_migrations.TestIncrementalMigrations.test_partial_upgrade_failure_rolls_back_only_failing_step_and_restores_from_backup` | PASS |
| 备份恢复后再次迁移幂等 | 由上述升级、恢复与 fresh-v8 schema 对比组合覆盖 | PASS |

---

## 5. 实机观察与维护者特批

- **观察窗口口径**：v0.6.4 与 v0.6.5 核心逻辑未变，合并为同一观察窗口；维护者主动重启/停止不计为故障。
- **受控离线演练摘要**（2026-12-29）：
  - 风控 `shadow` 采样 3 次差异为 `0`；`active` dry-run、审批流与重启持久性 4 项定向测试全通过；
  - `simulate_state.py` 4 场景昼夜模拟均覆盖 P1 休眠且无临界抖动，双内核对比 `passed=true`；`sleep_consolidation` 与双尺度集成测试全通过；
  - P0-1 / P1-1 / P1-6 串联 13 项定向测试全通过。
- **后台日志核查与特批放行（2026-12-30）**：
  - 12-30 日志覆盖 `00:34:21`–`20:26:45`，与前一份轮转日志（止于 `12-29 23:01:03`）间存在约 1 小时 33 分钟空档；只读副本确认 schema 为 `v8`，存在夜间反思与快照备份记录，`bot.log` 无 ERROR/Traceback。
  - 维护者于 2026-12-30 确认该 1h33m 空档为**手动停止**（不计为故障），并**特批放行**后台观察门禁，允许 `v0.7.0` 收口发布。

---

## 6. B 站实机观察例外（显式风险接受）

- **维护者决定（2026-12-30）**：在 B 站账号当前不可测期间，直接启用单轨核心风控（已移除 `RISK_KERNEL_MODE` 与 `shadow` 分支，保留发布门禁、人工审批、白名单、限流和实弹缺仓库 fail-closed），不等待真实 B 站实机观察完成；后续账号恢复或实机出现问题再按需修复并补采证据。
- **保持未验证项（严禁在发布说明中写作 PASS）**：
  1. B 站真实核心风控实弹发布回执；
  2. 真实 412 响应及跨重启熔断；
  3. 真实账号下的发送去重；
  4. 真实 B 站账号限制、Cookie 或接口状态变化。

---

## 7. 已知限制与已关闭项

### 仍保留的限制（2 项）
1. **B 站真实账号观察未完成**：受账号条件限制，离线 Mock 证据不替代实机证据，待账号恢复后补采。
2. **`sleep_consolidation` 空批次无独立审计日志**：当前仅在产生状态变更时写日志，空结果批次无法单凭日志重放。
