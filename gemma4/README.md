# OpsGuard 代码修复 Agent 架构演进与消融套件（Gemma 4 31B）

本目录收录了从 OpsGuard 代码修复阶段提取并在统一 `Gemma 4 31B`（`gemma-4-31b-it-qat-w4a16-ct`）基座上演进的各版声明式 Agent 配置、自研纯标准库代码 ACI 工具（`ogt.py`）与逐题轨迹归因分析器（`eval/analyze_results.py`），同时与 `scripts/server/gemma_matrix.py`（默认 `--assets gemma4`）直接对接。

## 版本矩阵与架构差异

| 目录 | 对应版本 | 架构形态 | 预算（时长 / 计费调用 / 轮数） | 核心变化 | Kaggle 隐藏榜（Public / Private） |
|---|---|---|---|---|---|
| [`C0/`](C0) | `v2` 单角色基线 | 单角色修复 | `4 min / 40 calls / 50 turns` | 原版 `code_fix` 移植；无现成红测试时倾向回滚产出空补丁 | `0.12` / `0.13` |
| [`v3/`](v3) | `v3` 固定双角色 | `SequentialAgent` 串行 | `4 min / 40 calls / 50 turns` | 每题固定先跑只读诊断角色；修复角色无 `run_command` | `0.05` / `0.05` |
| [`v4/`](v4) | `v4` 双角色测试反馈 | `SequentialAgent` 串行 | `4 min / 40 calls / 50 turns` | 修复阶段补回 `run_command` 针对性测试反馈闭环 | `0.05` / `0.08` |
| [`v5/`](v5) | `v5` 预算与策略修正 | 单角色修复 | `8 min / 28 calls / 80 turns` | 题面即规格、分段调用提醒（第 18 次触发 `budget_warning`）、非空补丁门禁 | **`0.18` / `0.15`** |
| [`v6/`](v6) | `v6` 自研代码 ACI | 单角色 + `ogt.py` | `8 min / 28 calls / 80 turns` | 挂载纯标准库代码 ACI：AST 异构图 `locate`、语法门禁 `edit`、`sys.setprofile` 动态 `trace`、提交前 `check`（`SkillToolset` 安装与全仓 AST 扫描在大仓上引入调用与耗时损耗） | `0.17` / `0.13` |
| [`v7/`](v7) | `v7` 按需上下文隔离双角色 | 根修复者 + `agent_tool` | `8 min / 28 calls / 80 turns` | 在 `v6` 基础上以修复者为根，仅在首轮定位存在跨文件歧义时按需委派 1 次只读 `code_analyzer`（`skip_summarization: true`；与 `v6` 共享 `ogt.py` 及 28 次总调用池） | 暂缓提交（诊断对照） |
| [`v8/`](v8) | `v8` 零税精炼单角色 | 单角色零安装原生门禁 | `8 min / 28 calls / 80 turns`（单命令 `120s`） | 移除 `SkillToolset` / `install.py` / `ogt.py` 调用税与 `tests/` 盲区；保留原生 `py_compile` + `_swegemma_baseline` 差异提交门禁、批量 `git grep`/`sed`、第 6–10 次编辑窗口（硬截止第 12 次）及 `timeout 60` 三级测试回退 | `0.18` / `0.12` |
| [`v9/`](v9) | `v9` 证据门禁与提前收尾 | 零安装单角色，六个原生工具 | `8 min / 28 calls / 80 turns`（单命令 `240s`） | 恢复 `240s` 外层超时，按 `timeout -k 2s` 分级验证（90s / 冷导入 150s / 断言 30s）。`Calls 6-12` 读到源码证据后首次编辑，`budget_warning` 不触发 `get_status` 轮询。验证通过即收尾（Stop-on-Green），新增文件先 `git add -N`，确认基线 diff 非空后仅调用一次终止会话的 `submit_patch` | `0.17` / **`0.15`** |

## 本地与服务器评测说明

- 轨迹归因与翻转对比脚本：[`eval/analyze_results.py`](eval/analyze_results.py)（单元测试位于 [`eval/tests/test_analyze_results.py`](eval/tests/test_analyze_results.py)）。
- 远程集群 129 道公开题配对消融（`C0` / `C1` / `C2(v5)` / `C4(v6)` / `C5(v7)`）：见仓库根目录 [`scripts/server/run_gemma4_ablation.sh`](../scripts/server/run_gemma4_ablation.sh) 与 [`scripts/server/gemma_matrix.py`](../scripts/server/gemma_matrix.py)。
- 默认仍跑上述五组和两个分区。可用 `--arms all` 加入 `C6(v8)`、`C7(v9)`，或用 `--arms C2,C6,C7 --splits train_30 --output-dir runs/gemma4-v9-train` 单独比较三个单角色版本。组名可用空格分隔，续跑须保持清单一致。
- 本地交付目录中，`.venv/bin/python runs/v9_submission/validate_package.py` 校验现有归档，加 `--build` 从 `gemma4/v9/` 重建提交包、差异和清单。`runs/` 由 Git 忽略。
- 官方评测题目数据（`tasks.jsonl` 与 `snapshots/`）及官方判分 wheel 不随本仓库分发，请按比赛规则在已授权环境中单独拉取。
