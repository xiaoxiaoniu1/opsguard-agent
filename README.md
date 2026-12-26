# OpsGuard

**任务级隔离的 AIOps 根因诊断、代码修复与独立可信验证系统**

OpsGuard 是一套面向生产告警排障与故障修复闭环的 Python Agent 系统，采用「受控取证诊断 Agent + 隔离代码修复 Agent + 外部独立修复验证器」双阶段架构。系统通过任务级运行上下文（`RunContext`）、共享成本与轮数预算、白名单动作钩子（Hooks）以及不依赖模型自述的独立测试与观测核验机制，拦截无证据“假成功”报告并输出可审计的评测报告。

## 系统架构

![OpsGuard System Architecture](docs/images/opsguard-architecture.jpg)

主链路按任务隔离。离线进化只产出待选择的策略版本，线上请求不会修改共享 Skills 或模型权重。

| 边界 | 输入与处理 | 可审计输出 |
| --- | --- | --- |
| 诊断 | 告警、只读观测与当前策略。将入口服务与根因服务分开，按证据和置信度路由 | 脱敏观测、诊断、动作台账 |
| 修复 | 固定提交上的生产文件快照，主角色按需委派一次分析 | 补丁、自检摘要、工具轨迹 |
| 验证 | 独立检出可信基线及测试，核对目标修复、既有通过项和测试完整性 | 验证状态、提交与补丁哈希 |
| 策略进化 | 只挖掘开发集轨迹，独立复跑目标题和冻结验证集 | 提案、门禁报告、版本与回滚指针 |
| 基准评测 | 冻结题集、模型、预算和评分器，隔离实验分组 | 逐题 JSONL、配对翻转和成本分母 |

## 评测体系与外部 SOTA 基准参照

项目围绕「运维故障根因诊断」与「代码缺陷自动修复」两条核心能力线，在 **三套公开权威基准**（`OpenRCA 1.0`、`Gemma 4 Developer Agent`、`SWE-bench Lite`）上对照闭源旗舰、开源大模型与同量级小模型评估 Harness 工程增益，并以仓内对抗快照验证无故障零误动作边界。

| 能力域 | 评测基准与题量 | 核心评测指标 | 工程与安全约束指标 |
| --- | --- | --- | --- |
| **多模态根因诊断** | **OpenRCA 1.0**（335 题：Bank / Market / Telecom） | **Top-1 Accuracy**（组件+原因+时间全对）、**Partial Score** | **Evidence-Backed Rate**（观测证据支撑率） |
| **代码缺陷修复（竞赛基座）** | **Gemma 4 Developer Agent**（Kaggle 隐藏榜 + 公开 129 题） | **Resolved Rate**（干净沙箱官方验收测试通过率） | 非空补丁率、单题计费调用数、命令超时率 |
| **代码缺陷修复（通用迁移）** | **SWE-bench Lite**（300 题真实开源 Python Issue） | **Resolved Rate**（`% Resolved`） | 提交前语法门禁通过率、单题轮数与耗时 |
| **离线防误伤回归** | 仓内对抗集（9 个对照快照 / 13 个基础场景） | 诊断与路由联合通过率 | **False Auto-Action Rate = 0%**（零误自动处置） |

### 1. OpenRCA 故障根因诊断：2025–2026 官方榜单 vs 本项目 9B 实测

OpenRCA 要求模型在数十 GB 企业级原始指标、分布式调用链和海量日志中定位**根因组件、故障原因与精确发生时间**。以下外部数据直接引自微软官方在线榜单（`microsoft.github.io/OpenRCA`，含 **OpenRCA 1.0 `2026/02` 更新**与 **OpenRCA 2.0 `2026/07` 因果路径监督榜单**；截至 `2026/12`，`GPT-6.3`、`Claude 5.5`、`Gemini 4 Carbon` 尚未在该榜单单独发榜）：

#### (a) OpenRCA 1.0（335 题，与本项目完全同题集、同严格判分口径）

| 模型梯队（发榜时间） | 模型与执行框架 | 工具与安全边界 | Top-1 Accuracy (`correct`) | Partial Score | 证据支撑率 / 说明 |
| --- | --- | --- | ---: | ---: | --- |
| **2026 闭源旗舰 SOTA** (`2026/02`) | `Claude 4.6 Opus` + `RCA-Agent` | 开放任意 Python 脚本编写与执行 | **`36.42%`** | — | OpenRCA 1.0 官方榜最高分 |
| **2026 闭源旗舰** (`2026/02`) | `Claude 4.5 Opus` + `RCA-Agent` | 开放任意 Python 脚本编写与执行 | `28.36%` | — | 官方 `RCA-Agent` 基线 |
| **2026 闭源旗舰** (`2026/02`) | `GPT-5.2` + `RCA-Agent` | 开放任意 Python 脚本编写与执行 | `19.40%` | — | 官方 `RCA-Agent` 基线 |
| **2026 闭源旗舰** (`2026/02`) | `Gemini 3 Pro` + `RCA-Agent` | 开放任意 Python 脚本编写与执行 | `12.54%` | — | 官方 `RCA-Agent` 基线 |
| 2025 闭源旗舰（ICLR 2025 原论文） | `Claude 3.5 Sonnet` / `GPT-4o` + `RCA-Agent` | 开放任意 Python 脚本编写与执行 | `11.34%` / `8.96%` | — | 直接采样推理仅 `3.88%` / `3.28%` |
| 开源对照（ICLR 2025 原论文） | `Llama 3.1 Instruct` + `RCA-Agent` | 开放任意 Python 脚本编写与执行 | `3.28%` | — | 直接采样推理仅 `2.99%` |
| **本地 9B 小模型（本项目）** | `Qwen3.5-9B` + **OpsGuard `B0`**（原始切片） | **禁用任意 Shell，仅只读 `observe`** | `1.60%` (`test_250`) / `2.09%` (`all_335`) | `0.0530` | 证据支撑率 `99.2%`（v1 `B0`: `4.40%`） |
| **本地 9B 小模型（本项目）** | `Qwen3.5-9B` + **OpsGuard `B1`**（时序/因果画像） | **禁用任意 Shell，仅只读 `observe`** | `8.00%` (`test_250`) / `6.89%` (`all_335`) | `0.1623` | 证据支撑率 `99.2%` |
| **本地 9B 小模型（本项目）** | **`Qwen3.5-9B` + OpsGuard `B2`（画像 + 二轮独立审计）** | **禁用任意 Shell，仅只读 `observe`** | **`8.80%`** (`test_250`) / **`7.46%`** (`all_335`) | **`0.1776`** | **证据支撑率 `99.6%`（单卡 9B 无 Shell 达 `Gemini 3 Pro + RCA-Agent` 的 70% 水位）** |

#### (b) OpenRCA 2.0（`2026/07` 官方 `DeepResearch` 榜单：2026 新一代主力模型横向水位）

| 模型梯队 | 代表模型（官方 `DeepResearch` 框架） | 严格全对率 (`acc`) | 综合 `F1` | 因果路径准确率 (`Path-Acc`) |
| --- | --- | ---: | ---: | ---: |
| 2026 闭源第一梯队 | `Claude Opus 5` / `GPT-5.6 Sol` / `Claude Fable 5` | **`46.40%`** / `38.00%` / `35.20%` | `61.37%` / `54.43%` / `53.36%` | `68.80%` / `59.60%` / `62.00%` |
| 2026 闭源主流梯队 | `Grok 4.5` / `Claude Sonnet 5` / `GPT-5.5` / `Gemini 3.6 Flash` | `33.60%` / `27.20%` / `26.80%` / `26.40%` | `45.90%` / `43.20%` / `41.57%` / `41.53%` | `50.00%` / `50.00%` / `47.80%` / `49.00%` |
| 2026 开源与国产旗舰 | `Kimi K3` / `DeepSeek V4 Pro` / `GLM-5.2` / `Qwen 3.7 Max` | `28.00%` / **`23.60%`** / `21.40%` / **`21.00%`** | `43.83%` / `36.83%` / `37.23%` / `36.83%` | `50.80%` / `42.00%` / `44.40%` / `45.40%` |
| 2026 轻量级模型参照 | `DeepSeek V4 Flash` / `StepFun 3.7 Flash` / `Seed 2.0 Lite` | `20.64%` / `14.23%` / `14.20%` | `35.10%` / `24.84%` / `24.83%` | `42.89%` / `30.26%` / `30.20%` |

> 注：即便在 2026 年挂载重型 `DeepResearch` 框架，`DeepSeek V4 Pro`（`23.60%`）、`Gemini 3.1 Pro`（`23.40%`）与 `Qwen 3.7 Max`（`21.00%`）在运维根因精确命中上依然只有 20% 出头；`OpsGuard B2` 在单张 `RTX 3090 (24GB)` 且严禁开放通用 Shell 的生产安全约束下，将本地 `9B` 小模型封存集 `Top-1` 从 `1.60%` 推升至 `8.80%`（相对 `v1 B2` 提升 `+83.3%`，`Partial Score` 提升 `+122.3%`，McNemar 配对检验 `p = 0.00028`）。

### 2. Gemma 4 Developer Agent 代码修复：竞赛隐藏榜与公开 129 题参照

该基准固定使用 `gemma-4-31b-it-qat-w4a16-ct` 量化基座与官方 `swegemma` 判分器。需注意**线上 Kaggle 隐藏榜**（多文件复杂仓 + 12 小时总时限）与**线下 129 道公开开发题**难度分布差异显著，不可跨集合直接比较绝对数值：

| 评测子集 | 方案 / 版本 | 架构与预算策略 | Public / 公开集通过率 | Private Score | 参照说明 |
| --- | --- | --- | ---: | ---: | --- |
| Kaggle 隐藏榜 | 官方入门示例（Starter Baseline） | 默认提示词 + 开启 3 个代码图工具 | `0.03` | `0.01` | 官方初始基线 |
| Kaggle 隐藏榜 | **OpsGuard `C0 (v2)`** | 教学单角色移植（`4m / 40 calls`） | `0.12` | `0.13` | 无现成红测试时易回滚产出空补丁 |
| Kaggle 隐藏榜 | **OpsGuard `v3` → `v4`** | `SequentialAgent` 固定双角色（无/有测试反馈） | `0.05` → `0.05` | `0.05` → `0.08` | 证明测试反馈有效，但固定前置串行诊断挤占预算 |
| Kaggle 隐藏榜 | **OpsGuard `C2 (v5)`** | 单角色契约化 + 分段预算（`8m / 28 calls / 240s`） | **`0.18`** | **`0.15`** | **本项目当前已测最高私榜分（纯零样本 Harness，无 LoRA）** |
| Kaggle 隐藏榜 | **OpsGuard `C4 (v6)` / `C6 (v8)`** | 挂载 `ogt.py` 代码 ACI / 去税 `120s` 紧超时 | `0.17` / `0.18` | `0.13` / `0.12` | 验证了 Skill 启动调用税及 `120s` 过短超时对大仓的影响 |
| Kaggle 隐藏榜 | **OpsGuard `C7 (v9)`** | 零税证据门禁 + 分级限时 + `Stop-on-Green` + 提交前硬门禁 | `0.17` | **`0.15`** | 私榜从 `v8` 的 `0.12` 回升至 `0.15` 追平 `v5`（见 [`gemma4/v9/`](gemma4/v9)） |
| Kaggle 隐藏榜 | 社区开源高分 Notebook（`PatchSmith V7` / `Budget-Aware V10` / `Ayush LoRA V9`） | 单角色分段预算或叠加编辑 LoRA（`8m / 28 calls`） | `0.20` – `0.22` | `~0.12` – `0.17` | 社区公开高分方案（受单次采样方差影响私榜普遍位于 `0.12–0.17`） |
| Kaggle 隐藏榜 | 竞赛合法终榜 Top-1（金牌榜首） | 针对性 `LoRA` 后训练（SFT / GRPO）+ 混合检索与预算控制 | — | **`0.22`** | **清榜后真实合法最高分**（初榜 `0.34` 因注入运行时钩子偷读隐藏测试被官方取消资格） |
| **公开开发集（129 题）** | 社区 `Gemma 4 31B` 标准基线（`swegemma`） | `gemma-4-31b-it-qat-w4a16-ct`（32k 上下文沙箱） | **`53–54 / 129`（`~41%–42%`）** | — | 部分题目受离线沙箱缺失测试依赖限制（换用大型教师模型在同一沙箱上限约 `58–59 / 129`，即 `~45%`） |

### 3. SWE-bench 代码修复：2026 最新一代闭源、开源与中小模型水位参照

需要特别说明行业榜单演进背景：`swebench.com` 官方 **SWE-bench Lite（300 题）** 榜单自 `2025/09` 起已基本停止收录新旗舰（封榜最高为 `Claude 4 Sonnet` 的 `60.33%` 与开源 `Qwen3-Coder-30B-A3B` 的 `49.67%`）；2026 年初至年中主力模型统一汇报 **SWE-bench Verified（500 题）**，而在 `Claude Opus 5`（`97.0%`）与 `GPT-5.6 Sol`（`96.2%`）将 `Verified` 刷至接近饱和后，**2026 年底最新发布的 `Claude Opus 5.5`、`GPT-6.3 Astra`、`Gemini 4 Carbon / Neon` 已转向更难的 `SWE-bench Pro` 与 `Terminal-Bench 4.1` 披露成绩**。下表将三代同源口径一并对齐，方便对照本项目本地 9B / 31B 实验：

| 模型梯队 | 代表模型（截至 2026.12） | SWE-bench Lite (300 题历史封榜) | SWE-bench Verified (500 题主流口径) | 2026 下半年新一代基准 (`SWE-bench Pro` / `Terminal-Bench 4.1`) | 对本项目的参照意义 |
| --- | --- | ---: | ---: | --- | --- |
| **2026.12 最新闭源旗舰** | **`Claude Opus 5.5`**（Anthropic） | — *(未测旧榜)* | *前代 `Opus 5` 达 **`97.0%`** 饱和* | **`89.9%`** (`SWE-bench Pro`) · **`65.8%–66.2%`** (`Terminal-Bench 4.1`) | 当前闭源 Coding Agent 最高水位 |
| **2026.12 最新闭源旗舰** | **`GPT-6.3 Astra`**（OpenAI） | — *(未测旧榜)* | *前代 `GPT-5.6 Sol` 达 **`96.2%`*** | **`67.3%`** (`Terminal-Bench 4.1`) · **`89.6%`** (`Vals Code Migration`) | 2026 年 12 月最新工程与推理旗舰 |
| **2026.12 最新闭源旗舰** | **`Gemini 4 Carbon / Neon`**（Google） | — *(未测旧榜)* | *前代 `Gemini 3 Pro` **`77.4%`*** | **`61%–65%`** (`Terminal-Bench 4.1`) · **`99.2%`** (`SWE-bench Pro V2`) | Antigravity 主力长程代码模型 |
| 2025–2026 初闭源榜单基线 | `Claude 4 / 4.5 Opus & Sonnet` | **`60.33%`** (`Claude 4 Sonnet`) | `76.8% – 79.2%` (`Claude 4.5 Opus`) | — | `SWE-bench Lite` 官方榜闭源封顶值 |
| **2026 开源超大旗舰** | **`DeepSeek-V4 Pro`** / **`Qwen3.5-397B-A17B`** | *前代 `DeepSeek-V3`: `36.67%`* | **`80.6%`** / **`76.4%`** | — | 2026 开源百亿/千亿 MoE 最高水位（同榜 `MiniMax M2.5`: `75.8%`, `GLM 5`: `72.8%`） |
| **2026 开源中量级（30B–35B）** | **`Qwen3.5-35B-A3B`**（激活 3B MoE） | *前代 `Qwen3-Coder-30B-A3B`: **`49.67%`*** | **`~69.2%`** | — | 高性价比轻量激活 MoE 对照线 |
| **2026 开源 31B（本项目修复基座）** | **`Gemma 4 31B`**（Google 开源） | *服务器待实测配对消融* | **`52.0% – 53.9%`** | — | 与本项目 `Gemma 4` 竞赛同基座，比 2025 同级 `32B`（`30.7%`）大幅跃升 |
| **2026 开源 9B–12B（本项目单卡档）** | **`Qwen3.5-9B`** / **`Gemma 4 12B`** | *前代 7B 仅 `1.8%`（微调 `11.7%–16.3%`）* | **`~55.0%–56.4%`** / **`47.3%`** | — | **2026 新一代 9B–12B 小模型已跨过可用门槛，极具 Harness 消融价值** |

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

### 模型、遥测与工具契约

[`build_options`](agent/core/options.py) 按角色选择模型与端点。全局配置为 `AIOPS_MODEL`、`AIOPS_LLM_BASE_URL`、`AIOPS_LLM_API_KEY` 和 `AIOPS_LLM_AUTH_TOKEN`。在 `AIOPS_` 后插入 `DIAGNOSE_` 或 `FIX_` 即可独立覆盖，例如 `AIOPS_FIX_MODEL`。空值继承全局设置。清单记录模型名，凭证仅在运行环境中提供。主链路使用 Claude Agent SDK，服务器基准驱动直接访问本机 vLLM 的 OpenAI 兼容端点。

[`observe`](agent/integrations/ops_tools.py) 保留原始字段及快照键，另附指标趋势、相对基线偏移和异常调用跳。四份 [Skills](.claude/skills) 规定取证顺序、异常特征及缺证据时的降级条件。[`OpenRCAObservationBackend`](agent/integrations/openrca_adapter.py) 按任务时间窗只读查询指标、日志与链路。Fault-Free Profile 默认使用故障窗口之前 1,800 秒的均值、总体标准差、P95、峰值 Z 分数和首次异常时间，过滤晚于任务截止点的数据。平坦基线无法定义 Z 分数时保留未知。

[`code_aci.py`](agent/core/code_aci.py) 仅用 Python 标准库构建 AST 引用图、定位符号、执行唯一匹配与语法门禁编辑，支持隔离复现追踪和提交前检查。[`fix_tools`](agent/integrations/fix_tools.py) 只开放受控定位、编辑、检查与可选的只读 `code_analyzer`。分析最多委派一次，在共享预算内预留最多 8 轮。三个开关为 `AIOPS_FIX_ENABLE_ACI`、`AIOPS_FIX_ENABLE_SANDBOX_CHECK` 和 `AIOPS_FIX_ENABLE_ANALYZER`，默认开启。候选目录 `workspace/repair` 仅存获准生产文件，公开冒烟检查在平级 `repair_sandbox` 副本运行。只有 `verify_candidate()` 能给出验证通过状态。

### OpsHarness 离线双门禁

[`mine`](agent/evolution/miner.py) 只接收显式标记为 `dev` 或 `dev_50` 的运行记录。缺少分区、标签冲突或开发集与验证集交叉时，流程抛出 `DataLeakageError`。提案绑定父快照的 SHA-256 和至少两个不同的开发集运行 ID。每条提案只修改一份手册或新增一张经验卡。手册保留 YAML 头，增删合计最多 30 行。经验卡按内容去重，每次检索最多三张，合计不超过 1,500 字符。

[`DualGateVerifier.evolve`](agent/evolution/gate.py) 用相同输入和预算分别回放父策略与候选策略，每轮检查平均工具调用次数、轮数和耗时。

1. **Gate 1** 只重跑证据关联的开发集失败题，要求通过数净增至少一题。
2. **Gate 2** 重跑冻结验证集，要求原先通过的每道题仍然通过，误自动处置率不升高。
3. **Compose** 将多个合格提案应用到同一父版本，再跑一次 Gate 2。合并冲突或复验失败会拒绝整批。

通过后，[`SkillRegistry.promote(policy, parent, proposals, reports)`](agent/evolution/registry.py) 将策略和审计记录写入内容寻址的快照，校验后原子替换 `CURRENT`。`_store` 保留为兼容别名。拒绝记录存放在 `rejected/`。回滚前会重新验证目标版本的 SHA-256。将 `AIOPS_EVOLUTION_SNAPSHOT` 指向注册表时，任务启动时读取当前版本。指定某个 `v-…` 快照目录可跨任务固定版本。

## 目录结构

```text
OpsGuard-Agent/
├── agent/
│   ├── run.py                   # 端到端任务编排、置信度分流与报告汇总入口
│   ├── demo.py                  # 本地自包含多故障 Git 夹具与全链路离线验证演示
│   ├── evolution/               # 轨迹挖掘、提案、双门禁、注册表和 CLI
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
│   │   ├── code_aci.py          # 纯标准库代码定位、编辑、追踪与自检
│   │   └── publisher.py         # 绑定验证补丁哈希的受控分支/PR 发布器
│   └── integrations/
│       ├── ingest.py            # 告警标准化接入与 TTL 去重
│       ├── ops_tools.py         # 指标、日志、Trace 与变更快照查询工具集
│       ├── fix_tools.py         # 修复 MCP、沙箱检查和只读分析委派
│       ├── openrca_adapter.py   # 按时间窗查询历史遥测与正常态画像
│       ├── memory.py            # 故障工单持久化记忆
│       ├── rag_tool.py          # 历史案例检索工具（支持离线无依赖降级）
│       └── feishu.py            # 告警报告推送与人工接管通知集成
├── eval/
│   ├── run.py                   # 批量场景评测 CLI 入口
│   ├── grader.py                # 诊断、路由、独立验证与发布多维评分器
│   ├── multi_run.py             # 多轮稳定性评估执行器
│   ├── openrca_runner.py        # 分层冻结、逐题评分与断点续跑
│   ├── report_suite.py          # 跨基准分表与配对复算
│   └── aggregate.py             # 统一分母指标统计与成本汇总
├── gemma4/                      # Gemma 4 31B 代码修复演进套件（C0, v3..v9）与轨迹归因器
├── scripts/server/              # rsync、Slurm、vLLM 与三套基准驱动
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

### 2. 诊断与防捷径回归

`eval.run` 默认检查 13 个内部场景。`--contrastive` 选择 [9 个对抗场景](eval/contrastive_expected.json)，每组三题共享告警，改变观测快照。评分器核对成功观测的来源、目标和数量。只写出结论而未取证会触发 `UNBACKED_GUESS`。内部失败分类还覆盖误自动处置、超时、路由、语法及独立验证退化。

以下预检不调用模型，也不连接服务器。

```bash
.venv/bin/python -m eval.run --dry-run
.venv/bin/python -m eval.run --contrastive --dry-run
.venv/bin/python -m pytest -q tests/test_stage4_evolution.py tests/test_stage5_report_suite.py
(for file in scripts/server/*.sh scripts/server/*.sbatch; do bash -n "$file" || exit 1; done)
bash scripts/server/sync_to_server.sh --dry-run
bash scripts/server/serve_vllm_qwen35_9b.sbatch --dry-run
bash scripts/server/serve_vllm_gemma4_31b.sbatch --dry-run
.venv/bin/python scripts/server/run_openrca_ablation.py --dry-run
bash scripts/server/run_gemma4_ablation.sh --dry-run
.venv/bin/python scripts/server/run_swebench_eval.py --subset lite --dry-run
```

在已配置 SDK 模型服务的环境中，可按 [`.env.example`](.env.example) 提供运行时设置。需要真实修复验证时，通过 `AIOPS_VERIFICATION_POLICY_PATH` 指定受信策略。下面的单题和对抗集均使用冻结观测，仍会发起模型请求。

```bash
.venv/bin/python -m agent.run --evaluation \
  --alert alerts/contrastive/c2_checkout_5xx.json \
  --observation-snapshot eval/snapshots/contrastive/c2_downstream_flag.json
.venv/bin/python -m eval.run --contrastive --reports-dir runs/contrastive
.venv/bin/python -m eval.report_suite --internal "$(ls -dt runs/contrastive/experiment_* | head -1)" \
  --output-dir runs/contrastive-report
```

### 3. 检查开发轨迹与管理策略

将 `DEV_RUN_1`、`DEV_RUN_2` 设为含 `report.json`、`events.jsonl` 的开发运行目录。可选的 `--grades` 接收按 `run_id` 关联的评分 JSONL。将 `CASES_JSON` 设为回放文件路径，文件中的 `dev`、`val` 两个对象按任务 ID 索引，每项包含 `alert`、`snapshot` 和评分要求。以下示例中只有 `evolve` 调用 SDK。它默认生成经验卡，也可用 `--target-skill memory-oom` 指定一份手册。

```bash
registry=runs/evolution_registry
.venv/bin/python -m agent.evolution.cli mine "$DEV_RUN_1" "$DEV_RUN_2"
.venv/bin/python -m agent.evolution.cli evolve --registry "$registry" --cases "$CASES_JSON" \
  "$DEV_RUN_1" "$DEV_RUN_2"
.venv/bin/python -m agent.evolution.cli status --registry "$registry"
# 需要回滚时，填写已核对的完整 version_id
.venv/bin/python -m agent.evolution.cli rollback --registry "$registry" "$VERSION_ID"
```

## Slurm 评测部署

### 同步与依赖

以下操作需要已授权的 SSH 配置、空闲计算资源和合法取得的数据集。所有命令均从对应机器的仓库根目录执行。同步使用 SSH 批处理模式，不删除远端文件。默认跳过 Git、工作区、运行记录、虚拟环境、缓存、私有配置与密钥文件。历史提交只读取 `submission/`，远端另建 `gemma4/`。若本地竞赛归档位置不同，设置 `OPSGUARD_GEMMA_ARCHIVE` 指向含 `03-我的四次提交` 和 `05-改进实验` 的父目录。

```bash
# 本地。预演仅打印命令，确认目标后才执行最后一行。
export OPSGUARD_SSH_TARGET=opsguard-cluster  # 替换为本机 SSH 配置中的主机别名
export OPSGUARD_REMOTE_DIR=/data1/xli/AIOPs/OpsGuard-Agent
bash scripts/server/sync_to_server.sh --dry-run
bash scripts/server/sync_to_server.sh
```

服务器端将三套依赖与现有 vLLM 环境分开安装。Gemma 的官方 wheel 需要 Python 3.12 以上，任务依赖需与快照环境匹配。以下以 Python 3.13 运行 Gemma。SWE-bench 驱动使用 [mini-SWE-agent 2.1.0](https://github.com/SWE-agent/mini-swe-agent/blob/v2.1.0/src/minisweagent/run/benchmarks/swebench.py) 与 [SWE-bench 4.1.0](https://github.com/SWE-bench/SWE-bench/tree/v4.1.0/swebench/harness)。

```bash
# 服务器
export OPSGUARD_REMOTE_DIR=/data1/xli/AIOPs/OpsGuard-Agent
cd "$OPSGUARD_REMOTE_DIR"
export PYTHONDONTWRITEBYTECODE=1 PIP_CACHE_DIR="$PWD/runs/cache/pip"
python3.11 -m venv .venv
.venv/bin/python -m pip install -r requirements-lock.txt
.venv/bin/python -m pip install pyarrow  # 仅 Parquet 数据需要
(cd gemma4/wheels && sha256sum -c SHA256.txt)
python3.13 -m venv .venv-gemma
.venv-gemma/bin/python -m pip install gemma4/wheels/*.whl 'google-adk==1.39.1'
python3.11 -m venv .venv-swe
.venv-swe/bin/python -m pip install 'mini-swe-agent==2.1.0' 'swebench==4.1.0' httpx
sinfo -p partition_1 -N -o '%N %t %G'
squeue -p partition_1
```

| 资源 | 默认值或准备条件 |
| --- | --- |
| vLLM | `OPSGUARD_VLLM` 默认 `/data1/xli/conda_envs/hello_agents/bin/vllm`。`OPSGUARD_VLLM_CACHE` 默认 `/data1/xli/vllm_cache` |
| 诊断 | `OPSGUARD_QWEN_MODEL_DIR` 默认 `/data1/xli/model_cache/modelscope/Qwen/Qwen3.5-9B`，回环端口 18100 |
| 修复 | `OPSGUARD_GEMMA_MODEL_DIR` 默认候选路径 `/data1/xli/model_cache/modelscope/gemma-4-31b-it-qat-w4a16-ct`。投递前确认实际权重路径与 [Gemma 4 工具解析器](https://docs.vllm.ai/projects/recipes/en/stable/Google/Gemma4.html) 可用，回环端口 18101 |
| OpenRCA | 在 `data/openrca/` 放置 Bank、Telecom、Market，包含 query.csv、配套 record.csv 和 telemetry，或适配器支持的显式任务表 |
| Gemma | 在 `data/gemma4/` 放置授权的 tasks.jsonl、snapshots/、wheels/ 和 sandbox/。同步的三个核心 wheel 不包含题库与任务依赖 |
| SWE-bench | 可读取 Hugging Face 测试集与官方实例镜像。生成时使用支持用户命名空间和 fakeroot 的 Singularity，判分可另选 Rootless Docker |

作业默认申请 `partition_1` 的 node4、2 张 GPU、16 核和 64 GB 内存。用 `sbatch --nodelist=...` 选择已确认空闲的其他计算节点。若同节点已有 wsdm 作业、端口占用或权重路径缺失，启动脚本退出。通过 `OPSGUARD_PORT` 覆盖端口，仅允许 18100–18110。可按需从受信环境注入 `OPSGUARD_VLLM_API_KEY`。服务只监听 `127.0.0.1`，健康探针和模型名核对通过后输出 `READY`，在同一作业内执行随附命令，结束时只回收本次启动的服务。按资源情况逐项提交，跟踪 `opsguard-*-<jobid>.log`。

### OpenRCA 诊断与策略进化

```bash
.venv/bin/python -m eval.openrca_runner --data-root data/openrca --output-dir runs/openrca-split
sbatch scripts/server/serve_vllm_qwen35_9b.sbatch \
  .venv/bin/python scripts/server/run_openrca_ablation.py --data-root data/openrca --resume
.venv/bin/python -m agent.evolution.cli status --registry runs/openrca/evolution_registry
```

按系统分层，故障模板与共享事件整体分配，默认种子 `20261222`。开发题只用于轨迹挖掘和目标复验，验证题只用于门禁。锁定策略后分别输出封存 `test_250` 与含开发、验证题的 `all_335`。主比较采用封存集的严格 Top-1；同时给出部分得分、Top-3、组件、原因、时间和证据覆盖率。通过与否由评分器判定，重试过程看不到答案。

| 组 | 观察与策略 | 每题最大尝试 |
| --- | --- | ---: |
| B0 | 只读基础观测，不读取前置窗口，无 Skills 和经验 | 1 |
| B1 | 对齐 Skills 与 Fault-Free Profile | 1 |
| B2 | B1 加一次独立复核 | 2 |
| B3 | 从 B1 的 dev_50 轨迹生成提案，依次通过目标题和 val_35 门禁后，使用冻结策略复核 | 2 |

B3 用 [`infer_target_skills`](agent/evolution/proposer.py) 匹配失败类型、症状和对应开发题的公开描述。每个命中且已安装的手册各生成一条独立提案，另生成一张经验卡。无匹配时只提议经验卡。公开题面只辅助选择手册，验证集和测试集不参与路由。

| 典型症状 | 目标手册 |
| --- | --- |
| 依赖、5xx、trace | `dependency-error` |
| 内存、OOM | `memory-oom` |
| 积压、lag、Kafka | `queue-backlog` |
| CPU、延迟、热点 | `resource-cpu` |

每次尝试默认最多 8 轮，每轮输出上限 1,024 Token。B2 和 B3 的预算上限一致，实际消耗由逐题 usage 统计。探针执行中断会停止本轮，不会将中断记为提案被拒。修复数据或端点后，用原参数加 `--resume` 继续。无晋升时 `evolution.json` 保留父版本并标记 `promoted=false`。评测期间保持 `CURRENT` 与冻结版本一致。

### Gemma 4 公开题配对消融

```bash
sbatch scripts/server/serve_vllm_gemma4_31b.sbatch \
  bash scripts/server/run_gemma4_ablation.sh --data-root data/gemma4 --resume
```

使用 `swegemma eval --sandbox subprocess`。只在获准的隔离任务环境中执行，子进程工作目录无法提供完整的操作系统隔离。C0 为历史教学单角色，C1 保留 C0 提示词并采用 v5 的预算和采样配置，C2、C4、C5 分别使用 v5、v6 自研 ACI、v7 按需双角色。优先读取同步的题号；缺失时按仓库比例和种子 `20261201` 冻结 30 题，余下 99 题留出。校验无重叠、无遗漏。每个分组调用 `analyze_results.py` 输出逐题 CSV 与 Markdown，留出集结果与 Kaggle 隐藏榜分开记录。

### SWE-bench 修复与独立判分

```bash
sbatch scripts/server/serve_vllm_gemma4_31b.sbatch \
  .venv-swe/bin/python scripts/server/run_swebench_eval.py --subset lite --resume
# Verified 使用独立目录
sbatch scripts/server/serve_vllm_gemma4_31b.sbatch \
  .venv-swe/bin/python scripts/server/run_swebench_eval.py --subset verified --resume
```

两组共享 Gemma 端点和题目，默认每题 40 次模型调用、每次最多 2,048 个输出 Token。mini 组使用原版 `DefaultAgent`、基准提示和镜像内命令工具。OpsGuard 组限定定位、读取、编辑、一次只读分析和自检。两组生成时只接收题号和公开问题。Lite 300 题、Verified 500 题分别写入 `runs/swebench-{lite,verified}/` 下两组的 `predictions.jsonl` 及逐题检查点。

- **源码隔离**。优先读取宿主机可见的 `/testbed`。若宿主机无法直接访问，驱动通过 [Singularity 的 `env.execute`](https://github.com/SWE-agent/mini-swe-agent/blob/v2.1.0/src/minisweagent/environments/singularity.py) 列出相对路径，在宿主机筛选后才分批读取获准源码。测试、受保护文件及链接不会进入候选工作区。
- **提交自检**。`check` 先运行本地 `pre_submit_check`，再用容器解释器在临时目录对修改后的文件运行 `py_compile`。为避免超出命令行参数长度限制，压缩并编码后的载荷超过 120,000 字节时仅执行本地检查，容器检查标记为 `skipped_too_large`。自检不执行候选代码，也不挂载隐藏测试补丁。最终差异仅包含初始快照内获准的生产 `.py` 文件。语法检查结果不计入解题通过率。

生成完成后，按 `grading_commands.json` 选择判分运行时。以下以 Lite 为例。Singularity 路径挂载只读补丁和官方生成的测试脚本，再调用官方日志评分函数。Rootless Docker 路径检查用户套接字和 rootless 标志，调用官方 `swebench.harness.run_evaluation`。可用 `OPSGUARD_DOCKER_HOST` 指定其他本机用户套接字。两种运行时分别报告。

```bash
.venv-swe/bin/python scripts/server/run_swebench_eval.py --subset lite --grade singularity
.venv-swe/bin/python scripts/server/run_swebench_eval.py --subset lite --grade docker
```

## 统一报表与复算

三套驱动均支持 `--resume`。修改题集、策略、模型、驱动或预算后应使用新的 `--output-dir`。按已有实验选择参数，`--internal` 接受含 `manifest.json` 和 `multi_run_*.jsonl` 的单次实验目录。示例汇总所有已完成的服务器实验。

```bash
.venv/bin/python -m eval.report_suite \
  --openrca runs/openrca --registry runs/openrca/evolution_registry \
  --gemma4 runs/gemma4 --swebench runs/swebench-lite --swebench runs/swebench-verified \
  --output-dir runs/report-suite
```

- `report.json` 与 `report.md` 从逐题记录及门禁审计重算。相同面板核对清单 ID、评分器版本、任务身份与分区。脚本替身 `scripted`、冻结快照回放 `replay` 与真实模型 `live_llm` 分表。历史记录缺失来源时应从原实验核对，报表拒绝猜测。
- 计划题数、实收、已判、未知分别展示。配对只统计双方均已判定的共同题，按组列出增益、退化、失败转移、P50/P95 耗时、已知费用和未知费用次数。预测文件与判分文件按 SHA-256 绑定。没有判分的补丁保持未知。
- `resume.md` 保留可核对的实验要点。真实外部对照未完整实测时保留 `[待服务器实测填充]`。门禁按最后决定计数，单列确实出现退化的候选和组合。

独立验证器的基础协议见 [架构说明](docs/reliability-stage2/architecture.md) 与 [评测说明](docs/reliability-stage2/evaluation.md)。
