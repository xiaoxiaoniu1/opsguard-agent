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
- 单独的 `aiops-agentic-rl` 后训练源码尚未取得权限；当前完成目标是应用工程闭环。SFT/GRPO 是后续扩展，不宣称已具备原作者的完整后训练流水线。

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

下一小步从“Agent 引擎深度解析”开始，先理解生成器与异步消息流，再写最小执行封装的成功路径。T2–T5 的业务代码与行为测试尚未完成，学习者理解检查保持未验证。

## GitHub 同步方式

服务器目录是学习与运行工作区，本机目录是同一提交历史的镜像。首期由本机已登录的 GitHub CLI 完成推送，不把本机 GitHub 登录凭证复制到服务器。

首次初始化只提交学习说明、第一轮需求和忽略规则。以后每节完成后：检查修改 → 在服务器验证 → 创建一个小提交 → 同步 GitHub。提交说明写清新增行为和实际验证命令，不能把未运行的验证写成已通过。

当前进度应以 Git 历史和本人的验证记录为准。
