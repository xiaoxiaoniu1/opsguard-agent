# 来源与适配说明（v8 零税精炼单角色版）

本配置沿用淮南（HuaiNan，HuaiNan54321）的 AIOps 教学项目代码修复流程，直接以 `v5`（Public `0.18` / Private `0.15`）单角色提交包为父基线演进，并结合 `v6`（Public `0.17` / Private `0.13`）的线上消融复盘去除全部自研 Skill 安装开销。原作者版权、学员授权条款和历史授权记录随包保留。

针对 `v6` 实测暴露的四项预算与耗时损耗，`v8` 做出如下关键改进：
1. 移除 `SkillToolset`（`install.py` / `ogt.py`），消除每题开局 1～2 次计费调用税、全仓 AST 解析卡顿及 `tests/` 搜索屏蔽问题，恢复单条 `git grep` 同时发现源码与对应单测文件的能力；
2. 将首次源码落笔窗口收紧至第 6～10 次计费调用（硬截止第 12 次），鼓励利用初始提示自带的 `Workspace Layout` 并通过单条 `sed` 批量同读目标实现与调用方/测试片段；
3. 将单命令超时从 `240s` 收紧至 `120s`（单测命令限时 `60s`），补充 `unittest` 与内联断言回退路径，防止单个挂死测试吞噬 8 分钟总预算；
4. 将 `v6` 的提交前语法门控与基线补丁核验浓缩为零安装的原生单条命令（`py_compile` + `git status --short` + `_swegemma_baseline` 完整 diff），并在终止前校验 `submit_patch` 的 `patch_size > 0`。

调用分段与预留收尾预算参考 Igor Zharov 的 Budget-Aware Coding Agent v2（Notebook V10）及 Hanif Noer Rofiq 的 PatchSmith（Notebook V7），参考记录见 `source_manifest.json`。基座使用比赛提供的 `gemma-4-31b-it-qat-w4a16-ct`。
