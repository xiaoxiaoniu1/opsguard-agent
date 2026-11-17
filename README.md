# OpsGuard 第二阶段：任务隔离与可信验证

2026-11-17：在个人 SDK 底座上接入参考项目的业务链路，完成任务上下文、共享预算、可追踪执行、受控工具、独立修复验证和统一评分器。改造范围与来源记录见 [阶段架构](docs/reliability-stage2/architecture.md) 和 [参考导入清单](docs/reliability-stage2/reference_manifest.json)。

当前可运行的是离线回归和真实本地 Git/pytest 验证；真实模型、Docker/Kubernetes、Milvus 和 GitHub 发布需另行验收。模拟响应不会记作模型实测成绩。旧课程记录完整保留在下方，仅表示当时进度。

## 当前开发仓库

- GitHub：[xiaoxiaoniu1/opsguard-agent](https://github.com/xiaoxiaoniu1/opsguard-agent)，私有独立仓库。
- 默认开发分支：`main`。本地 `origin` 指向新仓库，提交后执行 `git push` 即同步到这里。
- 旧学习仓库保留为 `learning-origin` 远端；原学习阶段 `main` 保留在 `archive/learning-main-20261118`，第二阶段快照保留在 `codex/reliability-stage2`。
- 仓库包含 Agent、评测、测试、Skills、示例告警、依赖锁定文件和文档；凭据、虚拟环境、运行报告及模型文件由 `.gitignore` 排除。原始来源、署名和授权文件继续保留。

## 快速开始

需要 Python 3.11 或更新版本及 Git；本次已在 Python 3.11.15 和 3.14.5 验证。

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-lock.txt
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m agent.demo --output runs/offline-demo
```

也可以运行 `.venv/bin/python -m pytest -q`；`pytest.ini` 将默认收集限制在 `tests/`，避免把演示产物中的故障夹具当作项目回归测试。`requirements-lock.txt` 固定本次验证依赖，`requirements-dev.txt` 保留直接开发依赖范围。测试均使用模拟模型或本地夹具，不请求真实模型服务。离线演示会留下 report、trace、补丁和 pytest 证据；每次使用新目录，输出路径见终端摘要。演示中排序错误被修复，其他既有失败仍保留。

## 配置真实任务与评测

复制 `.env.example` 到本地 `.env`，按需设置模型端点与运行限制；凭据文件不加入 Git。CLI 入口：

```bash
.venv/bin/python -m agent.run --alert alerts/s10_ranking.json --evaluation \
  --verification-policy /absolute/path/to/policy.json \
  --observation-snapshot /absolute/path/to/observations.json
.venv/bin/python -m eval.run --dry-run
```

上面的策略和快照路径需要替换为操作方准备的真实文件。`--evaluation` 关闭记忆读写、通知、线上处置和发布；未提供观测快照时返回“观测不可用”，没有可信修复策略时保持“未验证”。实际模型调用仍需已配置的模型服务。批量评测使用环境变量 `AIOPS_VERIFICATION_POLICY_PATH`、`AIOPS_EVAL_OBSERVATIONS_PATH`，详见 [评测说明](docs/reliability-stage2/evaluation.md)。

诊断使用受控 `observe`/`remediate` 工具；修复模型只产出候选代码，验证器独立判定。发布必须显式使用 `--publish`，不能与 `--evaluation` 同时使用。原始 PR 场景标签没有放宽，发布关闭不算 PR 成功。

应用层目录与权限检查尚不等于 OS 级沙箱。真实执行不可信代码时，需要额外的受限容器环境；本次没有宣称完成该部署边界。

---

## 历史课程与第一阶段记录（保留原文）

# AIOps 学习与渐进实现

按淮南的《AIOps-Agent-简历项目教学文档》顺序学习，在自己的私有仓库中逐节实现、验证和提交。

## 学习资料与版本

- 主教程：[飞书教学文档](https://zcnii5t1bwjj.feishu.cn/docx/LJSUdmaZrop80UxCGg9ch986nRg)。2026-10-13 核对页面显示最后修改于 2026-10-06。
- 参考实现：[HuaiNan54321/AIops-agent](https://github.com/HuaiNan54321/AIops-agent)。固定参考提交：`9e84c80bee0450570966ffc6a406d2eef9042dc6`。
- 学习仓库：[xiaoxiaoniu1/aiops-agent-learning](https://github.com/xiaoxiaoniu1/aiops-agent-learning)，设为 private。
- 作者代码、教程和示例的权利仍归原作者；保留参考实现中的 LICENSE、授权条款和署名，不把配套材料公开发布。

## 工作位置

```text
/data1/xli/AIOPs/
├── reference/AIops-agent/       作者参考实现，阅读用，不加入学习仓库
└── aiops-agent-learning/        自己逐步写的实现、学习记录和验证结果
```

服务器是 `xli@10.160.8.128`，实际主机名为 `node1`。目录放在 `/data1`，该分区本次检查约有 42T 可用；账户 home 所在分区已接近满载。

## 目前的学习方式

2026-10-13 已确认：Python 3.11.4 和 Git 2.34.1 可用；Docker 已安装，但当前账户无 Docker daemon 权限；Node、npm、Claude CLI、kubectl、kind 尚未找到。

用户选择暂时不申请容器环境，先学习并实现核心代码。因此：

- 按原文阅读顺序推进，不换成 LangGraph 或另一套 Agent 框架。
- 先用可控的模拟 SDK 消息和工具结果检查流程；这些结果明确标为“模拟验证”。
- Claude Agent SDK 的真实模型调用，在运行依赖和鉴权准备好后另做验证。
- Milvus、真实 Prometheus/Jaeger、Docker/kind 故障环境、真实 OOM 和自动止血，保留为后续完整验收项目。
- 原仓库已有的报告是作者的结果，不计作本学习仓库的复现成绩。
- 2026-10-19 已取得 `aiops-agentic-rl` 后训练源码。按 2026-10-22 的决定，先完成本项目的 Agent 工程并验收，再做 SFT/GRPO；训练源码可读不等于已经运行训练。

## 10天Agent学习与实现

从 2026-10-22 作为 D1，目标在 10 个学习日内完成 Agent 工程主线，D10 对应 10 月 31 日。下面是学习目标；只有有代码、运行记录和理解证据后才记录完成。某天未掌握的内容接着做，不跳过失败检查，也不因到日期就转去训练。

| 学习日 | 原教程章节 | 当天形成的内容 | 过关依据 | 实际状态 |
|---|---|---|---|---|
| D1 · 10/22 | 系统全景、Agent引擎 | 共用执行封装；理解 async/await、消息流和终态 | 成功、超时、错误、限制、空流、取消等12项模拟测试 | 代码与模拟测试已通过；学习者复述待完成 |
| D2 · 10/23 | 结构化输出 | Diagnosis/修复结果契约、校验、有限重试与降级 | 正常JSON可校验，缺字段/非法类型/重试耗尽有明确结果 | 待逐节实施 |
| D3 · 10/24 | 低置信度与混合根因路由 | 诊断到报告、人工、受控处置、代码修复的编排 | 固定输入覆盖各分支；证据不足时不自动处置 | 待逐节实施 |
| D4 · 10/25 | 安全边界 | hook、命令与目标白名单、处置台账 | 允许/拒绝/越权用例；许可记录与实际执行结果分开 | 待逐节实施 |
| D5 · 10/26 | 提示词与Skills | 诊断提示词、排查手册、日志/指标/trace取证接口 | 一条证据能追到诊断字段；条件齐备再做真实模型调用 | 待逐节实施 |
| D6 · 10/27 | 记忆与Agentic RAG | 工单保存、按需检索、不可用时降级 | 有关/无关工单、检索失败均有预期行为；真实向量库另验 | 待逐节实施 |
| D7 · 10/28 | 代码修复与验证 | 在项目自己的练习目录定位问题、修改、运行测试 | 修复前红测试→修复后绿测试；不以模型自述代替日志 | 待逐节实施 |
| D8 · 10/29 | 支撑工程 | 告警JSON接入、TTL去重、本地报告与人工接管信息 | 相同告警去重、TTL到期可重试、失败可向人解释 | 待逐节实施 |
| D9 · 10/30 | Eval | 固定案例、诊断/路由/修复指标、失败分析 | 离线回归可重复；模拟、真实模型、真实故障结果分别统计 | 待逐节实施 |
| D10 · 10/31 | 端到端演示与表达 | 告警→取证→诊断→分流→验证→报告；运行说明与项目总结 | 从干净入口重复演示，核对测试、日志、GitHub和未完成项 | 待逐节实施 |

每天先读下方原文入口和当前模块，再解释一个概念、实现一个小步骤、在服务器验证、保存小提交。当天记录继续写进本仓库的 Markdown，自己的耗时、复述和问题由学习者填写。D2–D10 的具体代码和验收逐节确定，当前四份已批准文件只覆盖 D1 执行封装。

**D10 的完成状态分开记录：** 核心工程与模拟闭环、真实模型调用、真实故障诊断/自愈。后两项需要可用模型鉴权和隔离故障环境；没有准备好就记录阻塞，不能把模拟结果记为完整生产栈复现。当前不要求在 16GB 本机启动整套故障系统，也不提前安装训练框架。

### 今天先做什么

进入服务器执行：

```bash
cd /data1/xli/AIOPs/aiops-agent-learning
.venv/bin/python -m unittest discover -s tests -p 'test_sdk_runner.py' -v
```

这条命令会运行模拟测试，不调用模型、不注入故障。随后阅读 [D1讲解与实际证据](docs/01-执行底座学习记录.md#2026-10-22续课d1执行封装)，对照 `agent/core/sdk_runner.py`；先解释 `async for` 为什么用于读取消息流，再复述一次成功与一次失败的返回结果。

## 按原文章节推进

表中的提交名是未来完成对应实现并验证后使用的建议，不代表现在已经完成。

| 顺序 | 原文入口 | 阅读时抓住的问题 | 逐步形成的实现或记录 | 完成后建议提交 |
|---|---|---|---|---|
| 1 | [使用指南与简历写法参考](https://zcnii5t1bwjj.feishu.cn/docx/LJSUdmaZrop80UxCGg9ch986nRg#HMdEd6Nf8owHUxxFdJRclzMSnjy) | 这个系统接收什么、解决什么、怎样证明做过 | 用自己的话说明诊断、止血、代码修复的区别；只记录自己的验证结果 | `docs: explain project goals` |
| 2 | [系统架构全景](https://zcnii5t1bwjj.feishu.cn/docx/LJSUdmaZrop80UxCGg9ch986nRg#Q0tCdoH9novU2Yxf3pFcMs6fnme) | 为什么是一个引擎、诊断和修复两趟；编排层负责什么 | 画出告警到报告的数据流，标出两种 Agent 的权限、输入和输出 | `docs: map architecture and data flow` |
| 3 | [Agent 引擎深度解析](https://zcnii5t1bwjj.feishu.cn/docx/LJSUdmaZrop80UxCGg9ch986nRg#S5wtdIOzxojMqDxDjhccV9finkb) | 异步消息流怎样收成一个结果；怎样限轮数、超时和成本 | `agent/core/sdk_runner.py`、最小配置；先验证成功、超时、SDK 错误、预算/轮数终止 | `feat: add agent execution wrapper` |
| 4 | [结构化输出](https://zcnii5t1bwjj.feishu.cn/docx/LJSUdmaZrop80UxCGg9ch986nRg#EtjTdyq2HokEzFx3gASc6G3InCb) | 为什么路由不能依赖自由文本；校验失败如何处理 | `agent/core/schema.py`，随后接入诊断校验、有限重试和兜底 | `feat: validate diagnosis and repair outputs` |
| 5 | 同章“路由：低置信度逃生口 + 混合根因双走” | 什么情况只报告、交人工、修复代码，或两条支路都走 | `agent/run.py` 的小规模路由；先用确定性结果模拟诊断/修复调用 | `feat: route diagnosis outcomes` |
| 6 | [安全边界](https://zcnii5t1bwjj.feishu.cn/docx/LJSUdmaZrop80UxCGg9ch986nRg#XYOsd00EnoIFSUxaaRfcXnsTnId) | 为什么提示词不够；怎样限定可执行动作和目标 | `agent/core/remediation.py`、`hooks.py`；先验证允许/拒绝决策和执行台账，不对共享服务器做故障操作 | `feat: enforce tool policies and action ledger` |
| 7 | [提示词工程与 Agent Skills](https://zcnii5t1bwjj.feishu.cn/docx/LJSUdmaZrop80UxCGg9ch986nRg#JOM9dxl6wobeOexyFGlc9M7pnve) | 如何关联指标、日志、调用链；Skill 如何指导判定 | `agent/agents/prompts.py`、排查手册；结合已验证的规则接入真实诊断调用 | `feat: add diagnostic prompts and skills` |
| 8 | [记忆 + Agentic RAG](https://zcnii5t1bwjj.feishu.cn/docx/LJSUdmaZrop80UxCGg9ch986nRg#ETZedwwzyo6IJgxFIoKcsO1kn8c) | 谁写工单、谁决定检索；检索失效为什么不能拖垮主流程 | `agent/integrations/memory.py`、`rag_tool.py`；先验证停用/故障降级，Milvus 实测等待服务可用 | `feat: add incident memory and retrieval` |
| 9 | [代码修复 Agent + s4 真实闭环](https://zcnii5t1bwjj.feishu.cn/docx/LJSUdmaZrop80UxCGg9ch986nRg#Q93OdKd8KopWqmxgaTLcpzyRnAf) | 运行的服务、Git 提交和修复目标如何对应；为何测试通过才提 PR | `agent/agents/code_fix.py`，在隔离的练习服务中制造红测试、修复并变绿；真实 OOM 后续补验收 | `feat: implement verified code repair flow` |
| 10 | [支撑工程](https://zcnii5t1bwjj.feishu.cn/docx/LJSUdmaZrop80UxCGg9ch986nRg#MCJedmj66onQaZxOKIUcNwepnef) | 重复告警为何不能重复处理；失败如何反馈给人 | `agent/integrations/ingest.py`、`feishu.py`；验证 TTL、去重和未配置 webhook 时的本地输出 | `feat: add alert ingestion and human handoff` |
| 11 | [Eval](https://zcnii5t1bwjj.feishu.cn/docx/LJSUdmaZrop80UxCGg9ch986nRg#B9Cndn34Ko8nH6xUbCmcaC3lnSb) | 怎样分别量定位、分类、路由、修复、耗时和 PR 成功 | `eval/`、场景矩阵；先做离线回归，再做真实模型/真实环境评测，分别报告 | `feat: evaluate diagnostic and repair workflows` |
| 12 | [面试表达与题库](https://zcnii5t1bwjj.feishu.cn/docx/LJSUdmaZrop80UxCGg9ch986nRg#ZEb5dxn5dooPt7xixfLcG8vtnEg) | 哪些机制自己实现、哪些结果亲自验证，哪些仍未完成 | 整理自己的设计取舍、失败案例、实测数据和可演示命令 | `docs: summarize verified implementation` |

这是原文章节的学习顺序。个别依赖会先用很小的模拟输入补上，等读到所属章节后再替换为完整模块；不会为了先跑通而一次生成全仓库代码。

## 每节怎样合作

1. 我给出本节的原文入口和一个项目内的具体例子。
2. 你先用自己的话解释本节的输入、输出和关键选择。
3. 确定本轮的行为目标、实现方案、任务和验收条件，再只写这一轮需要的文件。
4. 在服务器执行验证，保留实际输出；将“读过”“写过”“运行验证过”分开记录。
5. 完成一个可解释的小改动后检查 diff、提交并同步 GitHub，再进入下一节。

后续学习笔记使用 Markdown，可在 Obsidian 中打开；实际用时、完成情况和理解记录由学习者填写。

## 第一课：系统架构

先读“使用指南”和“系统架构全景”。再打开参考实现的 `agent/run.py`，只追踪控制流，不要求现在看懂全部依赖。

这个项目的关键分工是：**Agent 判断如何调查；普通程序决定怎样接入、分流、降级和保存结果。**

请用自己的话解释以下四点，作为开始写执行底座前的理解检查：

1. 诊断 Agent 和代码修复 Agent 的职责、权限有什么不同？
2. 为什么同一个引擎要运行两趟，而不是让一个 Agent 同时调查、改代码和操作服务？
3. `online_op`、`code_fix`、`info_only` 各意味着什么？低置信度时如何处理？
4. 为什么“模型说已经重启”不能作为自动止血成功的依据？

## 当前编码范围

四份文件均已获用户确认，按“小步骤 → 原理讲解 → 实际验证 → 学习者复述”推进。

第 1 课已完成项目环境和 SDK 导入验证：Python 3.11.4、claude-agent-sdk 0.2.105、pip check 通过；没有执行模型请求。教程和实际记录见 [第 1 课学习笔记](docs/01-执行底座学习记录.md)。

2026-10-22 已按批准的 T2、T3 写入执行封装与12项模拟行为测试，并在服务器通过；语法检查通过。T4 的讲解和实际记录已提供，C18 学习者复述仍未完成；代码验证通过不等于已经掌握。T5 的同步状态以 `checklist.md` 和 Git 历史为准。

## GitHub 同步方式

服务器目录是学习与运行工作区，本机目录是同一提交历史的镜像。首期由本机已登录的 GitHub CLI 完成推送，不把本机 GitHub 登录凭证复制到服务器。

首次初始化只提交学习说明、第一轮需求和忽略规则。以后每节完成后：检查修改 → 在服务器验证 → 创建一个小提交 → 同步 GitHub。提交说明写清新增行为和实际验证命令，不能把未运行的验证写成已通过。

当前进度应以 Git 历史和本人的验证记录为准。
