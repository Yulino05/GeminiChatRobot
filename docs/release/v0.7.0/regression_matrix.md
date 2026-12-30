# v0.7.0 回归门禁矩阵

本矩阵记录 Phase 4 定向门禁。所有测试均由 `python -m unittest discover -s tests -v` 离线执行，未连接真实网络、LLM、WebSocket 或生产数据库。

| 门禁 | 测试用例 | 结果 |
| --- | --- | --- |
| 主动分享发送失败零脏写（P0-1） | `main_process.test_reflection_and_lifecycle.TestReflectionAndLifecycle.test_proactive_share_send_failure_does_not_dirty_state_and_allows_retry` | PASS |
| B 站审批发送后、标记前崩溃不重发 | `modules.test_bili_risk_kernel.TestBiliPublicRiskKernelPhase5.test_crash_after_post_before_mark_sent_aborts_on_restart_and_never_reposts` | PASS |
| 审批重复点击同一 ID 最多发送一次 | `modules.test_bili_approval.TestBiliManualApprovalPhase5.test_admin_commands_list_approve_once_reject_and_permission_guard` | PASS |
| 出站意图幂等预占 | `modules.test_runtime_state_store.TestRuntimeStateStore.test_outbound_intents_idempotent_claim_rejects_all_existing_statuses` | PASS |
| 412 熔断跨重启仍拦截 | `modules.test_risk_reducer.TestRiskReducer.test_412_risk_blocked_trips_immediately_and_persists_across_simulated_restart` | PASS |
| 公域风控跨重启闭环 | `modules.test_bili_risk_kernel.TestBiliPublicRiskKernelPhase5.test_e2e_public_risk_kernel_active_closed_loop_across_restarts` | PASS |
| 实弹缺少运行态仓库 fail-closed | `modules.test_bili_risk_kernel.TestBiliPublicRiskKernelPhase5.test_active_mode_live_without_runtime_state_repo_fails_closed` | PASS |
| 公域记忆召回零私域查询 | `modules.test_memory_recall.TestMemoryRecallAction.test_public_channel_context_is_fail_closed_with_zero_queries` | PASS |
| P1-5 主链路与巩固并发写入 | `main_process.test_sleep_consolidation_concurrency.TestSleepConsolidationConcurrency.test_main_chain_writes_while_batch_waits_after_commit` | PASS |
| P1-5 首条/中段/末条中断续跑幂等 | `main_process.test_sleep_consolidation_concurrency.TestSleepConsolidationConcurrency.test_interrupted_batches_resume_to_same_state` | PASS |
| P1-5 墓碑候选不复活 | `main_process.test_sleep_consolidation_concurrency.TestSleepConsolidationConcurrency.test_tombstoned_candidate_cannot_reappear_after_interruption` | PASS |

全量结果：474 项通过（Phase 2 退役 4 项 `legacy` 专属状态核/双核对比用例后对账），退出码 0。

