# OpsGuard 在 Gemma 4 Developer Agent 竞赛中的适配

本包对应 OpsGuard 主分支提交 `b533a092caf0b3a31052b2c8eff54160f53015a9`。OpsGuard 的业务链路参考了淮南（HuaiNan）的 AIOps 根因诊断 Agent 教学项目。原作者版权保留。

OpsGuard 的两阶段职责通过 ADK SequentialAgent 实现。诊断角色用只读仓库工具收集证据，诊断写入当前任务会话。修复角色读取诊断并写出候选源码改动，只提交补丁。Kaggle 为任务提供隔离工作区、会话预算、工具执行和独立补丁验证。评分采用比赛测试结果。

Gemma 4 31B QAT 基础模型、采样参数和每题预算沿用此前 0.12 版本。两角色共享每题 4 分钟、40 次工具调用和 50 轮预算。
