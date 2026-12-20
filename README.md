# OpsGuard

**任务级隔离的 AIOps 根因诊断、代码修复与独立可信验证系统**

OpsGuard 是一套面向生产告警排障与故障修复闭环的 Python Agent 系统，采用「受控取证诊断 Agent + 隔离代码修复 Agent + 外部独立修复验证器」双阶段架构。系统通过任务级运行上下文（`RunContext`）、共享成本与轮数预算、白名单动作钩子（Hooks）以及不依赖模型自述的独立测试与观测核验机制，拦截无证据“假成功”报告并输出可审计的评测报告。

## 系统架构

![OpsGuard System Architecture](docs/images/opsguard-architecture.jpg)

## 核心工程特性

- **告警接入、TTL 去重与任务级预算隔离（[`agent/integrations/ingest.py`](agent/integrations/ingest.py) · [`agent/core/run_context.py`](agent/core/run_context.py)）**
  - 支持标准化告警 JSON 接入与时间窗口 TTL 去重，避免故障风暴期间重复触发高成本诊断流水线。
  - 每次执行分配独立工作目录、事件轨迹日志（`events.jsonl`）与跨阶段共享的耗时、轮数及成本预算上限，子进程超时或取消时自动回收资源。
- **异步流式执行引擎与受控工具边界（[`agent/core/sdk_runner.py`](agent/core/sdk_runner.py) · [`agent/core/hooks.py`](agent/core/hooks.py)）**
  - 统一封装异步事件流消费与单次终态结算契约，精确区分正常完成、超时、轮数耗尽、空流与显式取消。
  - 模型不持有通用 Shell 权限：诊断阶段仅开放白名单校验的 `observe`（指标、日志、调用链、发布快照）与受控 `remediate` 工具，并将“权限获准”“动作执行完成”与“外部健康恢复”严格分为三级独立台账记录。
- **结构化根因校验与置信度动态分流（[`agent/core/schema.py`](agent/core/schema.py) · [`agent/run.py`](agent/run.py)）**
  - 对诊断输出执行严格 JSON Schema 校验与有限无工具格式修复；结合历史事件记忆与可降级 Agentic RAG（向量检索不可用时自动平滑降级，不阻塞主链路）。
  - 按根因类别与置信度动态路由至线上受控处置（`online_op`）、代码缺陷修复（`code_fix`）、仅输出分析报告（`info_only`）或低置信度人工升级接管通道。
- **候选补丁隔离与独立修复验证器（[`agent/agents/code_fix.py`](agent/agents/code_fix.py) · [`agent/core/verification.py`](agent/core/verification.py)）**
  - 修复模型仅在候选工作区生成代码补丁，模型的自述结论、自报测试日志或文件列表均不作为通过依据。
  - 独立验证器（`Independent Verifier`）锁定可信基线 Commit 与受保护测试集，在干净隔离副本中同时验证：**目标故障测试由红转绿、既有通过测试零回归、无测试被删除或跳过**，并绑定补丁哈希后方可进入显式开启的发布流程（[`agent/core/publisher.py`](agent/core/publisher.py)）。
- **可复现多轮离线评测体系（[`eval/`](eval)）**
  - 内置确定性故障夹具与多轮聚合评分器（[`eval/grader.py`](eval/grader.py) · [`eval/multi_run.py`](eval/multi_run.py)），评测模式（`--evaluation`）自动隔离记忆写入、外部通知与线上变更，统一输出定位准确率、路由准确率、真实验证通过率与任务总成本。

## 目录结构

```text
OpsGuard-Agent/
├── agent/
│   ├── run.py                   # 端到端任务编排、置信度分流与报告汇总入口
│   ├── demo.py                  # 本地自包含多故障 Git 夹具与全链路离线验证演示
│   ├── config.py                # 运行时预算、模型端点与安全策略配置
│   ├── agents/
│   │   ├── diagnose.py          # 第一阶段：受控取证与结构化根因诊断 Agent
│   │   ├── code_fix.py          # 第二阶段：候选工作区代码修复 Agent
│   │   └── prompts.py           # 诊断、分流与代码修复系统提示词模板
│   ├── core/
│   │   ├── sdk_runner.py        # 异步消息流执行器与终态结算封装
│   │   ├── run_context.py       # 任务级目录隔离、共享预算与事件审计台账
│   │   ├── execution.py         # 受控子进程执行、超时中断与回收
│   │   ├── hooks.py             # 工具参数白名单拦截与权限审计钩子
│   │   ├── remediation.py       # 线上止血动作策略与处置台账
│   │   ├── schema.py            # 诊断与修复输出契约校验及降级处理
│   │   ├── verification.py      # 外部独立修复验证器（基线锁定 + pytest 红转绿核验）
│   │   └── publisher.py         # 绑定验证补丁哈希的受控分支/PR 发布器
│   └── integrations/
│       ├── ingest.py            # 告警标准化接入与 TTL 去重
│       ├── ops_tools.py         # 指标、日志、Trace 与变更快照查询工具集
│       ├── memory.py            # 故障工单持久化记忆
│       ├── rag_tool.py          # 历史案例检索工具（支持离线无依赖降级）
│       └── feishu.py            # 告警报告推送与人工接管通知集成
├── eval/
│   ├── run.py                   # 批量场景评测 CLI 入口
│   ├── grader.py                # 诊断、路由、独立验证与发布多维评分器
│   ├── multi_run.py             # 多轮稳定性评估执行器
│   └── aggregate.py             # 统一分母指标统计与成本汇总
├── alerts/                      # 标准化故障告警评测场景集
├── tests/                       # 单元与全链路离线回归测试集
└── docs/reliability-stage2/     # 详细架构设计与评测协议规范
```

## 快速开始

### 1. 环境安装与离线回归测试

需要 Python 3.11+ 与 Git：

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-lock.txt

# 运行全套单元与回归测试集
.venv/bin/python -m pytest -q

# 运行自包含端到端离线修复与独立验证演示
.venv/bin/python -m agent.demo --output runs/offline-demo
```

`agent.demo` 会在全新运行目录自动构建多缺陷本地 Git 仓库夹具，完整执行「告警接入 → 受控取证诊断 → 候选补丁生成 → 独立验证器基线/修复后 `pytest` 对比 → 审计报告生成」，输出 `manifest.json`、`events.jsonl`、`patch.diff`、`verification.json` 与评分摘要。

### 2. 运行真实告警任务与批量评测

复制 `.env.example` 为 `.env` 并配置模型服务端点与预算阈值后，可通过 CLI 执行单条告警核验或批量基准评测：

```bash
# 评测隔离模式运行指定告警场景（关闭记忆污染、外部通知与自动发布）
.venv/bin/python -m agent.run \
  --alert alerts/s10_ranking.json \
  --evaluation \
  --verification-policy /path/to/policy.json \
  --observation-snapshot /path/to/observations.json

# 评测集配置预检与批量跑批
.venv/bin/python -m eval.run --dry-run
```

更完整的验证器判定规则与评测统计口径详见 [`docs/reliability-stage2/architecture.md`](docs/reliability-stage2/architecture.md) 与 [`docs/reliability-stage2/evaluation.md`](docs/reliability-stage2/evaluation.md)。
