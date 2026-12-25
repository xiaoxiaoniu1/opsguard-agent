# 来源与适配说明（v9 证据门禁与提前收尾）

本配置沿用淮南（HuaiNan，HuaiNan54321）的 AIOps 教学项目代码修复流程。原作者版权声明、学员授权条款和提交者此前确认的 Kaggle 评测授权记录随包保留。父基线为 `v5`（Public `0.18` / Private `0.15`），本版结合 `v8`（Public `0.18` / Private `0.12`）的消融反馈，继续使用比赛提供的 `gemma-4-31b-it-qat-w4a16-ct`、单角色和六个原生工具，无需安装额外工具。

1. 恢复单命令 `240s` 上限。聚焦测试限时 `90s`，观察到冷导入缓慢时可放宽到 `150s`，内联断言限时 `30s`，各级均用 `timeout -k 2s`。
2. 第 6～12 次计费调用为首次编辑窗口。先读目标行并核对契约，证据充分即修改。编译和聚焦行为验证通过后立即收尾（Stop-on-Green）。
3. 每题最多查询两次 `get_status`，剩余 10 次计费调用起直接使用自动附带的 `budget_warning`。
4. 新增生产文件先用 `git add -N` 纳入差异。最后一次编辑后合并检查语法、状态、基线差异统计与全文，确认生产补丁非空且符合题面。
5. `submit_patch` 会立即终止会话。所有检查均在提交前完成，最后只调用一次。

调用分段参考 [Igor Zharov 的 Budget-Aware Coding Agent v2（Notebook V10）](https://www.kaggle.com/code/flexonafft/gemma-4-budget-aware-coding-agent-v2)。验证预算和聚焦检查参考 [Hanif Noer Rofiq 的 PatchSmith（Notebook V7）](https://www.kaggle.com/code/hanifnoerrofiq/patchsmith-gemma-4-developer-agent)。来源、授权和参考提示哈希见 `source_manifest.json`。
