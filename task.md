# AIOps 第一轮核心编码任务

版本：2026-10-13。状态：四份文件已确认。2026-10-22 的 T1 复查、T2、T3、T4技术验证和T5提交同步已通过；T4学习者复述待完成。行为范围不变，继续逐课实施。

## File inventory

| Action | File | Responsibility |
|---|---|---|
| Create | requirements.txt | 固定 claude-agent-sdk==0.2.105 |
| Create | agent/__init__.py | 包入口 |
| Create | agent/core/__init__.py | 包入口 |
| Create | agent/core/sdk_runner.py | 唯一运行模块 run_sdk |
| Create / Test | tests/test_sdk_runner.py | 模拟异步消息流的行为验证 |
| Create | docs/01-执行底座学习记录.md | 本节解释、模拟验证结果与学习者理解检查 |
| Modify | README.md | 更新实际进度与运行命令 |
| Modify | spec.md、plan.md、task.md | 仅更新确认或任务状态，不擅改已确认行为 |
| Modify | checklist.md | 记录实际检查证据；未验证的项保持未通过 |

运行时目录 .venv 只建立在学习项目内，已由 .gitignore 排除。所有操作在 /data1/xli/AIOPs/aiops-agent-learning 中完成，作者参考源码保持原样。

## T1：建立个人环境并核对 SDK

完成状态：已验证。Python 3.11.4、SDK 0.2.105、类型导入和 pip check 通过；实际证据见 docs/01-执行底座学习记录.md。模型请求执行数为 0。

**Files:** requirements.txt；运行时目录 .venv。

**Covers:** 执行封装的依赖；F1、F5；N1、N2。

**Dependencies:** 用户确认 task.md 与 checklist.md。

**Steps:**

1. 重新核对账户、主机、项目目录和 Git 状态；若出现其他人的改动，先保留并处理冲突，不直接覆盖。
2. 用 Python 3.11 在项目内创建 .venv；若已有环境，先核对其解释器和依赖，不删除重建。
3. 写入固定 SDK 版本并使用项目解释器安装，不修改共享 base 环境。
4. 只导入 SDK 的 query、ClaudeAgentOptions、ResultMessage、AssistantMessage、SystemMessage，不启动模型客户端。

**Verification:** 运行：

```bash
.venv/bin/python -c 'import sys; from importlib.metadata import version; from claude_agent_sdk import query, ClaudeAgentOptions, ResultMessage, AssistantMessage, SystemMessage; assert sys.version_info >= (3, 11); assert version("claude-agent-sdk") == "0.2.105"; print("SDK import OK; no model request executed")'
```

预期退出码 0，SDK 版本一致。若安装或导入失败，记录实际错误并先解决依赖，不能把 T1 标记为完成。

## T2：写成功路径和消息收集

完成状态：2026-10-22 已通过。服务器先执行成功路径四项测试，4/4通过；统计缺失、真实零值和中间消息的处理与批准方案一致。

**Files:** agent/__init__.py、agent/core/__init__.py、agent/core/sdk_runner.py、tests/test_sdk_runner.py。

**Covers:** 执行封装、离线验证；F1、F2、F5。

**Dependencies:** T1。

**Steps:**

1. 先讲解 async、await、async for、消息流和 ResultMessage 各负责什么。
2. 使用 unittest.IsolatedAsyncioTestCase 建立测试类 TestSdkRunner。模拟 query 是接收 prompt/options 的异步生成器；用 patch 替换执行模块的 query，保留 SDK 的真实消息类型。
3. 写成功、缺失统计、实际零值和中间消息不参与最终统计四个用例，再实现 plan.md 的 run_sdk 接口直到这一组通过。
4. 返回 raw、structured、degraded、usage、cost_usd、num_turns、latency_s 七个字段；成功状态必须同时检查 subtype 和 is_error。
5. options 由调用方提供，不增加完整配置模块或自己写工具循环。

**Verification:** 运行：

```bash
.venv/bin/python -m unittest discover -s tests -p 'test_sdk_runner.py' -k success_preserves -v
.venv/bin/python -m unittest discover -s tests -p 'test_sdk_runner.py' -k missing_stats -v
.venv/bin/python -m unittest discover -s tests -p 'test_sdk_runner.py' -k zero_stats -v
.venv/bin/python -m unittest discover -s tests -p 'test_sdk_runner.py' -k intermediate_messages -v
```

预期四项均通过；用量与成本来自模拟终态，未知保持未知，耗时只检查有效非负，不设置易波动的性能阈值。

## T3：补齐失败、限制终止与取消

完成状态：2026-10-22 已通过。服务器完整模拟套件12/12通过；覆盖取消传播、空流、错误终态与限制终止，无真实模型请求。

**Files:** agent/core/sdk_runner.py、tests/test_sdk_runner.py。

**Covers:** 执行封装、离线验证；F3、F4、F5；N2、N3。

**Dependencies:** T2。

**Steps:**

1. 写超时、SDK 错误、错误终态、空结果流和取消的用例，再完成相应状态处理。
2. subtype 为 success 但 is_error 为 true 时返回 result_error；非成功终态保留原 subtype，也保留已提供的文本、结构化输出和统计。
3. 测试以 subTest 分别覆盖 error_max_turns 与 error_max_budget_usd，核对 prompt 和同一个 options 对象原样传递；不把模拟终止当作真实预算执行测试。
4. 外层超时转换为 timeout；SDK 异常只记录类型，不把完整异常文本放进结果。用一个人为构造的敏感标记验证该文本不会进入返回值。
5. 空流和仅含非终态消息的流都返回 missing_result。
6. 取消测试先等待模拟流开始，再取消外部任务，断言 CancelledError 继续传播。
7. 验证一次失败之后，下一次正常调用仍能成功。

**Verification:** 运行完整套件：

```bash
.venv/bin/python -m unittest discover -s tests -p 'test_sdk_runner.py' -v
```

预期本清单中的 12 个测试方法全部通过；子场景可以用 subTest，不增加新的测试框架。测试必须 patch query，不能实际连接模型或操作共享服务。

### 测试名称与目的

| Test | 检查目的 |
|---|---|
| test_success_preserves_terminal_payload_and_stats | 成功时七个结果字段、内容和统计正确 |
| test_missing_stats_remain_unknown | 缺失成本和用量保持未知 |
| test_zero_stats_are_preserved | 合法零值不被误当作缺失 |
| test_intermediate_messages_do_not_change_terminal_stats | 中间消息不污染终态统计 |
| test_success_with_is_error_is_degraded | 错误终态不能误报成功 |
| test_error_terminal_preserves_payload_and_stats | 非成功 subtype 和已提供数据仍保留 |
| test_timeout_returns_degraded_result | 超时返回可处理的状态 |
| test_sdk_error_records_only_exception_type | SDK 失败不泄漏完整异常文本 |
| test_failure_does_not_poison_next_run | 失败之后正常调用仍成功 |
| test_limits_and_options_are_forwarded | 限制传参和终止原因正确 |
| test_missing_result_is_degraded | 空流和非终态流不误报成功 |
| test_external_cancellation_propagates | 外部取消不被吞掉 |

## T4：记录验证与理解检查

完成状态：讲解、测试记录及语法检查已提供；学习者尚未复述，C18 保持未通过。见本课2026-10-22续课记录。

**Files:** docs/01-执行底座学习记录.md、README.md、checklist.md。

**Covers:** 学习记录；F5、F6；AC1–AC6。

**Dependencies:** T3。

**Steps:**

1. 用一个模拟诊断请求解释 prompt → options → 消息流 → ResultMessage → 结果字典，说明普通编排层怎样读取成功或降级状态。
2. 写清与作者实现一致的职责，以及本轮 options 整体传入、终态统计和离线测试的简化。
3. 保存实际解释器版本、SDK 版本、验证命令、测试输出和失败修正过程；标题明确注明“模拟验证”。
4. 在 checklist.md 中逐项记录实际证据，未执行、未通过或学习者尚未回答的项目保持未通过。
5. 让学习者用自己的话说明四个概念：请求、消息流、结束结果、降级。说明文字或讲解已提供不等于学习者理解已验证。

**Verification:** 引用 T3 的完整测试输出，并执行语法检查；只有运行代码或测试发生变化时才重跑完整套件：

```bash
.venv/bin/python -m compileall -q agent tests
```

预期语法检查退出码为 0，记录与 T3 实际测试输出一致。AC6 的理解检查以学习者实际回答为证据；若尚未回答，明确记录“理解检查尚未完成”，不阻止保存代码，但不能宣称本轮全部验收通过。

## T5：保存一个可复查的小提交并同步

完成状态：2026-10-22已核验。执行封装提交`fa881c6760a8fe10050da99923257081227d5c2f`在服务器、本机与GitHub main一致；两处工作区干净。之后只补写本次核验的状态记录。

**Files:** 本清单 File inventory 中的文件；仅提交实际完成的改动。

**Covers:** 学习记录与版本历史；F6。

**Dependencies:** T4 的代码验证通过；学习理解项可以继续保持未验证并明确记录。

**Steps:**

1. 检查 diff，只包含本轮执行封装、测试、依赖、学习说明和计划状态。
2. 确认 .env、.venv、模型、报告数据和作者参考源码未加入暂存区。
3. 创建一个说明新增行为和实际验证的提交，将服务器历史同步到本机，再由本机已登录的 GitHub 凭证推送私有仓库。
4. 比较服务器、本机和 GitHub main 的提交号，确认内容一致。

**Verification:** git diff --check 通过；git diff --cached --name-only 仅列出本轮允许文件；推送后服务器、本机和 GitHub main 的 HEAD 相同，Git 工作区干净。

## Execution order

```text
四份文件确认 → T1 → T2 → T3 → T4 → T5
```

## 任务自检

所有计划组件均有任务，F1–F6 均有覆盖。依赖按环境、成功路径、失败路径、证据与提交排列，没有循环。T1–T3和T4技术验证已执行；理解检查与版本同步按实际证据单列，不提前标为完成。
