# AIOps 第一轮核心编码验收

版本：2026-10-13。状态：用户已确认并授权实施；目前 C1、C2 已验证，其他项目保持未通过。

所有项初始保持未通过。只有执行验证并记录实际证据后才能勾选；本文件不是已通过的报告。本轮范围是模拟输入下的执行封装，不是完整 AIOps、真实模型或真实故障环境验收。

## 环境与依赖

- [x] C1（N1、N2）：项目内环境使用 Python 3.11 或更高版本，SDK 为 0.2.105。（证据：服务器导入检查退出码 0，实际 Python 3.11.4 / SDK 0.2.105，未执行 query；pip check 输出 No broken requirements found.）
- [x] C2（N2）：本次依赖安装落在项目 .venv，共享 base 与作者参考源码未作更改。（证据：sys.prefix 和 SDK 文件位置均在项目 .venv，include-system-site-packages=false；参考 sdk_runner.py 的 SHA-256 与安装前相同。详见本课学习记录。）

## Functional behavior

以下行为项统一使用完整验证命令，对照每项给出的测试名和输出。同一次运行证据可以覆盖多个检查，无需逐项重复执行：

```bash
.venv/bin/python -m unittest discover -s tests -p 'test_sdk_runner.py' -v
```

下表中的测试名是 task.md 要创建的明确方法，不是已经存在或已运行的测试。

- [ ] C3（AC1）：成功结果保留全部七个字段、文本、结构化内容和终态统计，耗时有效非负。（verify：test_success_preserves_terminal_payload_and_stats；expect：degraded 为 None，值与模拟消息一致。）
- [ ] C4（AC1）：缺失统计保持未知，实际零值完整保留。（verify：test_missing_stats_remain_unknown、test_zero_stats_are_preserved；expect：缺失成本为 None，缺失用量为空字典；已提供的零值不丢失。）
- [ ] C5（AC1、F2）：中间消息不累加进终态总统计。（verify：test_intermediate_messages_do_not_change_terminal_stats；expect：输出统计与终态一致，不是所有消息之和。）
- [ ] C6（AC2）：外层超时返回 timeout，调用方仍可读取统一结果。（verify：test_timeout_returns_degraded_result；expect：测试通过，无未处理超时异常。）
- [ ] C7（AC3、N2）：SDK 错误返回类型标记，完整异常文本不出现在返回值。（verify：test_sdk_error_records_only_exception_type；expect：含异常类型，不含测试中构造的敏感标记。）
- [ ] C8（AC3）：一次失败不会影响下一次正常执行。（verify：test_failure_does_not_poison_next_run；expect：第二次返回成功和预定内容。）
- [ ] C9（AC4）：prompt/options 原样传递，轮数与预算终止原因被保留。（verify：test_limits_and_options_are_forwarded 的两个 subTest；expect：分别返回 error_max_turns、error_max_budget_usd，限制参数仍存在于同一 options 对象中。）
- [ ] C10（AC5、F3）：success subtype 下的 is_error=true 不被当作成功，非成功终态仍保留已提供内容和统计。（verify：test_success_with_is_error_is_degraded、test_error_terminal_preserves_payload_and_stats；expect：状态分别为 result_error 和原 subtype，其他已提供字段不丢失。）
- [ ] C11（AC5）：空流和仅含非终态消息的流都返回 missing_result。（verify：test_missing_result_is_degraded 的两个 subTest；expect：无成功误报。）
- [ ] C12（AC5、N3）：外部取消向调用方传播。（verify：test_external_cancellation_propagates；expect：调用方收到 CancelledError，没有普通成功或降级返回值。）

## Integration and automated checks

- [ ] C13（F1、F5）：所有 12 个测试方法均调用实际 run_sdk，query 由测试替换为模拟异步生成器。（verify：运行完整 unittest 套件并核对覆盖清单；expect：12 个测试方法通过，无真实客户端或模型请求。）
- [ ] C14：代码与测试语法可编译。（verify：.venv/bin/python -m compileall -q agent tests；expect：退出码 0。）
- [ ] C15（F5）：完整验证命令可在服务器学习目录重复执行。（verify：.venv/bin/python -m unittest discover -s tests -p 'test_sdk_runner.py' -v；expect：全套通过，没有 Docker、GPU、向量库或 API 鉴权依赖。）

本轮未配置 lint、类型检查或打包流水线，不额外引入工具；语法检查与行为测试不称为完整 AIOps 构建验收。

## End-to-end scenarios

- [ ] C16（AC1、F5）：模拟请求 → options → 模拟 SDK 流 → 实际封装 → 可见统一结果。（verify：执行成功路径测试，并在学习记录中展示预定输入、输出和对应命令；expect：读者能复查这一轮流程，所有数字标为模拟数据。）
- [ ] C17（AC2、AC5）：超时、空流和外部取消的边界能分别辨认。（verify：执行三个对应测试并比较状态；expect：超时为 timeout，空流为 missing_result，取消继续传播，不混为成功。）

## 学习与交付

- [ ] C18（AC6）：学习者能用自己的话解释请求、消息流、结束结果和降级的关系。（verify：学习者提供实际回答，记录在学习笔记中；expect：解释符合本模块的真实流程。仅提供讲义不算通过。）
- [ ] C19（AC4、F5、N4）：证据说明模拟检查只覆盖传参和结果处理，不声称已验证真实引擎预算、真实模型或 AIOps 环境。（verify：比较学习记录、测试输出和本轮范围；expect：没有把作者报告或模拟数字记为本人实测。）
- [ ] C20（AC6、N2）：提交只含本轮允许文件，私有仓库收到同一提交。（verify：git diff --check、暂存文件清单及服务器/本机/GitHub main 的 HEAD；expect：三处相同，工作区干净，无凭证、虚拟环境、模型或作者参考源码进入提交。）

## Evidence recording

实施后为每项记录“检查编号、命令或观察、实际结果、通过/失败/未验证”，不先填通过。代码检查已完成但 C18 尚未获得学习者回答时，应分别报告代码验证状态与学习理解状态，不把两者合并。

## 验收自检

AC1–AC6 均有对应检查，包含成功流程和相关边界。当前只完成环境项 C1、C2；功能测试、真实调用与学习者理解没有被提前记作通过。
