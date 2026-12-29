# v0.7.0 实机观察门禁

## 1. 基线信息
- HEAD：`92127a5`（`92127a5cd1fe238b8415f0de3b010205767f1cf8`）
- 观察记录日期：`2026-12-29`
- unittest：通过 369 项，失败 0 项（退出码 `0`）
- verify_offline：退出码 `0`（`[SKIPPED] incremental static checks`、`[PASS] offline unittest`）
- eval_replay --dry-run：退出码 `0`
- 当前关键模式配置：`RISK_KERNEL_MODE=shadow`、`STATE_KERNEL_MODE=dual_scale`
- 代码过渡符号引用基线审计（相对 `ChatRobot/`）：
  - 风控过渡符号（`risk_kernel_mode|RISK_KERNEL_MODE|shadow_compare|shadow_diff|_evaluate_legacy_shared_dimensions`）：8 个文件共 69 处命中（`.env.example`: 1，`src/adapters/bilibili/adapter.py`: 29，`src/core/commands/bili_cmds.py`: 3，`src/core/config.py`: 6，`src/core/config_values.py`: 5，`tests/main_process/test_phase4_and_commands.py`: 3，`tests/modules/test_bili_approval.py`: 11，`tests/modules/test_bili_risk_kernel.py`: 11）
  - 状态过渡符号（`state_kernel_mode|STATE_KERNEL_MODE|_VALID_STATE_KERNEL_MODES|MOOD_REBOUND_HALF_LIFE_SECONDS|compare_scenario_kernels|compare-kernels`）：13 个文件共 66 处命中（`.env.example`: 1，`src/core/brain.py`: 2，`src/core/config.py`: 5，`src/core/config_values.py`: 4，`src/core/persona/state.py`: 20，`src/core/persona/state_math.py`: 1，`src/core/trigger_policy.py`: 1，`tests/main_process/test_dual_scale_integration.py`: 4，`tests/modules/test_config.py`: 14，`tests/modules/test_dual_scale_state.py`: 5，`tests/modules/test_state_and_timeline.py`: 3，`tests/modules/test_state_simulator.py`: 4，`tools/simulate_state.py`: 6）
- 脱敏说明：本文档已执行全量脱敏，未记录任何真实或模拟的 QQ 号、群号、B 站 UID、Cookie、API Key、绝对用户路径或消息正文；离线测试结果仅作代码基线快照，不代替实机观察证据。

## 2. 风控内核观察
- 观察时间范围：未提供证据
- shadow 差异计数：未提供证据（待维护者补充实机 `shadow` 阶段 Reducer 与旧共享维度判定的比对总数与差异计数）
- active 观察方式：未提供证据（当前配置为 `RISK_KERNEL_MODE=shadow`；待维护者记录切换到 `active` 的时间及方式：`BILI_DRY_RUN=true` 或白名单加人工审批）
- /b站状态快照摘要：未提供证据（待维护者提供脱敏后的 `/b站状态` 实机快照核对结果）
- 412 跨重启：未提供证据（待维护者核对 412 熔断在进程重启后仍然生效的实机记录）
- 重复发评检查：未提供证据（待维护者核对观察期内无重复发评记录）
- 结论：未提供证据

## 3. 双尺度状态内核观察
- 覆盖日期范围：未提供证据
- 完整昼夜：未提供证据（当前配置为 `STATE_KERNEL_MODE=dual_scale`，待维护者提供覆盖至少一个完整昼夜的实机运行记录）
- P1 休眠窗口：未提供证据（待维护者核对 P1 休眠窗口进入与自然恢复记录）
- sleep_consolidation：未提供证据（待维护者核对至少完成一次 `sleep_consolidation` 休眠巩固的实机记录）
- activity_mode 稳定性：未提供证据（待维护者核对中文四档 `activity_mode` 无临界抖动）
- 主人私聊 gate 一致性：未提供证据（待维护者核对主人私聊放宽语义与 `evaluate_response_gate` 一致）
- 结论：未提供证据

## 4. 挂机前补丁观察
- P0-1：未提供证据（主动分享发送失败不脏写；离线回归单测已覆盖，待维护者补充实机观察记录）
- P1-1：未提供证据（公域记忆召回不查询私域表；离线回归单测已覆盖，待维护者补充实机观察记录）
- P1-6：未提供证据（B 站实弹路径缺 `runtime_state_repo` 时 fail-closed；离线回归单测已覆盖，待维护者补充实机观察记录）
- 回退、异常或未覆盖路径：未提供证据（待维护者记录实机挂机期间是否存在回退、异常或未覆盖路径）
- 结论：未提供证据

## 5. Phase 0 判定
禁止进入 Phase 1，继续停留在 v0.6.4 观察或修复阶段
