# 第二阶段架构：让执行结论可以复核

本次保留 Claude Agent SDK、诊断与修复两角色，新增任务级控制与独立验证。参考业务源码的导入清单保存在 `reference_manifest.json`；个人仓原有 SDK 返回契约及其测试继续保留。

## 一次任务怎样运行

```mermaid
flowchart TD
    A[告警与可信任务配置] --> B[RunContext：独立目录、轨迹、共享预算]
    B --> C[诊断 Agent：受控取证]
    C --> D{诊断结果}
    D -->|低置信度或降级| E[保存证据并交人工]
    D -->|线上处置| F[受控执行器]
    F --> G[独立健康检查]
    D -->|代码修复| H[候选代码工作区]
    H --> I[可信基线与独立测试副本]
    I --> J{目标红转绿且无新增回归}
    J -->|通过| K[已验证补丁与提交]
    K --> L[显式启用的可信发布器]
    J -->|未通过| E
    E --> M[报告与统一评分]
    G --> M
    K --> M
    L --> M
```

## 阅读代码的七个入口

| 顺序 | 文件 | 需要理解的行为 |
|---|---|---|
| 1 | `agent/run.py` | 建立任务上下文、诊断分流、发布与验证分开、完整报告和总耗时 |
| 2 | `agent/agents/diagnose.py` | 清理评测答案字段、保留原上下文、无工具格式重试、降级传播 |
| 3 | `agent/core/sdk_runner.py` | 保留 SDK 七字段接口，消费消息流、记录工具事件、只结算一次终态 |
| 4 | `agent/core/run_context.py` 与 `execution.py` | 目录与台账隔离、共享时间/费用/轮数预算、子进程超时与取消回收 |
| 5 | `agent/agents/code_fix.py` | 模型只生成候选补丁；缺少可信策略不运行修复；验证后才进入发布步骤 |
| 6 | `agent/core/verification.py` 与 `publisher.py` | 固定基线、保护测试、目标红转绿、保留旧失败、绑定补丁哈希与发布 head |
| 7 | `eval/grader.py` 与 `aggregate.py` | 单一评分标准；缺标签与未知结果分开；统一分母与完整任务成本 |

工具入口在 `agent/integrations/ops_tools.py`，权限检查在 `agent/core/hooks.py`。诊断通过 `observe` 查询指标、日志、状态、调用链、feature flag 或发版快照；允许的变更通过 `remediate` 进入受控执行函数。模型不获得通用 Bash 权限，修复角色只操作候选目录内的文件工具。请求被允许、进程执行完成、服务恢复验证是三个不同状态。

## 独立验证怎样处理多个故障

可信策略固定仓库 commit、目标测试 ID、可改生产文件范围、测试目录和解释器。先在干净基线运行可信测试；再将候选生产代码差异应用到另一份可信副本中重跑。

必须同时满足：目标测试原本失败、修改后通过；原来通过的测试继续通过；原测试没有消失或被跳过；没有收集错误、超时或损坏报告。其他既有失败可以保留，因此整套 pytest 的退出码为 1 不一定代表本次目标修复失败。

模型提交的 `verified`、PR URL、测试日志、文件列表都不能决定最终成功。实际文件差异、补丁哈希和外部测试结果由验证器生成。发布器核对实际远端 head 与验证提交；`code_fix_verified` 和 `code_fix_pr` 是不同结果。

## 可运行的离线演示

```bash
.venv/bin/python -m agent.demo --output runs/offline-demo
```

演示自动创建一个小型本地 Git 仓，包含排序错误、另一个已有错误和一个正常函数。SDK 响应由明确标记的模拟模型提供；真实执行完整 `agent.run`、权限回调、消息轨迹、Git 差异和 pytest 基线/修复后验证。期望排序测试红转绿，正常测试保持通过，另一个旧失败保留。不会请求模型服务、修改线上容器、发送通知或发布 PR。

每次生成新的 `demo_<时间>_<ID>` 目录，旧演示不覆盖。终端返回 `summary.json` 所在目录和各证据路径；报告、manifest 都标记 `model_execution=simulated`。零模型费用是模拟输入，不能写成真实模型的成本结论。

常见产物：

```text
runs/offline-demo/demo_<时间>_<ID>/
├── fixture/                       # 原始两故障 Git 夹具
├── alert.json
├── observations.json              # 明确标记的模拟观测
├── verification-policy.json
├── summary.json
└── execution/<run_id>/
    ├── manifest.json
    ├── events.jsonl
    ├── report.json
    ├── patch.diff
    ├── verification.json
    ├── publication.json
    ├── demo-grade.json
    ├── oracle/                    # 基线、修复后逐测试结果与命令输出
    ├── verification/              # 可信基线与独立验证副本
    └── workspace/                 # Agent 可见诊断与修复工作区
```

## 当前验证范围

本次提供离线回归与真实本地 Git/pytest 验证。真实 LLM 工具调用、Docker/Kubernetes 故障恢复、Milvus 服务和 GitHub PR 发布仍需在对应环境单独验收。文件权限 Hook、无 Bash 工具和独立目录是应用层控制，尚未实现 OS 级沙箱；执行不可信仓库的 Python 测试时，应由部署方提供可丢弃的受限容器。

原始评测中要求 PR 的标签未放宽。默认发布关闭或缺少可信修复策略时，不能宣称这些场景已经全部通过。评测配置、快照格式与统计口径见 [evaluation.md](evaluation.md)。
