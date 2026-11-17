# 第二阶段实现方案

## 架构
保留个人 SDK 返回七字段契约，新增可选 RunContext。诊断和修复共同使用任务上下文；修复产物经过独立验证后才能交给可信发布器。所有事件先脱敏追加落盘。

## 分工
- F1/F2：core/run_context.py、core/execution.py、core/sdk_runner.py、agents/diagnose.py。
- F3：core/verification.py、core/publisher.py、agents/code_fix.py、core/schema.py。
- F4：core/hooks.py、core/remediation.py、agent/run.py。
- F5/F6：eval/grader.py、eval/metrics.py、eval/run.py、eval/multi_run.py、eval/aggregate.py、integrations/memory.py。

## 接口约定
RunContext.create(root, timeout_s, max_turns, max_budget_usd, evaluation=False)，含run_id、workspace、artifacts_dir、deadline、actions；emit(event, **data)、remaining_seconds()。SDK 原 options 参数保留；新增ctx/role/attempt。修复返回fix与meta，fix内 verification/publication 分开。grade 返回带status/actual/expected/reason的检查字典。

## 运行边界
生产动作默认关闭；不把普通cwd当OS沙箱。模型可写目录与可信验证目录分离，受保护测试不能来自模型工作区。发布器独立持有凭据，Agent环境清除GitHub token。回归测试使用 fake SDK/publisher 与本地临时Git仓。
