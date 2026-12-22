# 来源与适配说明

本配置沿用淮南（HuaiNan，HuaiNan54321）的 AIOps 教学项目代码修复流程。来源链是教学项目的 code_fix、OpsGuard 改造记录和 Gemma 4 比赛的 0.12 单角色包。v5 直接以 0.12 单角色包为基线。原作者版权、学员授权条款和历史授权记录随包保留。

比赛执行器将 YAML 加载为 Google ADK 单角色。每题预算从 4 分钟、40 次计数调用、50 轮改为 8 分钟、28 次、80 轮，单命令上限从 60 秒调为 240 秒，最大输出从 16,384 调为 8,192 token。英文提示按阶段分配定位、编辑和验证调用，在收尾阶段检查 diff 并提交一次。比赛的 test_patch 在评分容器应用，所以改前复现改为按需进行。环境受阻时保留有证据支持的改动，记录实际验证范围。

调用分段参考 Igor Zharov 的 Budget-Aware Coding Agent v2（Notebook V10）。验证预留和编译加针对性检查参考 Hanif Noer Rofiq 的 PatchSmith（Notebook V7）。主提示按本项目任务书重写，两份参考提示的哈希见 source_manifest.json。

- [Igor Zharov · Budget-Aware Coding Agent v2](https://www.kaggle.com/code/flexonafft/gemma-4-budget-aware-coding-agent-v2)
- [Hanif Noer Rofiq · PatchSmith](https://www.kaggle.com/code/hanifnoerrofiq/patchsmith-gemma-4-developer-agent)

基座使用比赛提供的 Gemma 4 31B QAT。此提交包评测 Python 仓库修复任务。

## v6 自研工具

沿用 v5 预算和采样参数。OpsGuard 代码图、唯一匹配编辑、语法门禁、运行追踪和检查工具均独立编写，仅依赖 Python 标准库。安装器内含与 ogt.py 逐字节相同的源码，兼容只下发单个脚本的执行器。所有改动仍以执行器独立评分为准。

## v7 按需分析

修复者掌握共享预算，定位仍有歧义时才委派一次。分析者仅声明 read_file 和 run_command，后者的只读用途与次数由提示词约束。

| AIOps `Diagnosis` / `run.py` | v7 |
|---|---|
| 可疑服务 | LOCATION |
| 证据（Prometheus / Jaeger / 部署记录） | EVIDENCE（grep 命中、执行轨迹） |
| 置信度，低于 0.6 转人工 | CONFIDENCE；为 low 时修复者先自己核实 |
| 文件线索 | RELATED / TESTS |
| 修复角色只在路由判定为代码缺陷时调用 | 分析者只在定位不明确时调用 |
