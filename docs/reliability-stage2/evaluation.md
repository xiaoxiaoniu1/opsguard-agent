# 第二阶段评测与证据口径

## 运行入口

在项目根目录执行：

```bash
.venv/bin/python -m eval.run --dry-run
.venv/bin/python -m unittest discover -s tests -p 'test_grader.py' -v
.venv/bin/python -m unittest discover -s tests -p 'test_eval_isolation.py' -v
```

第一条只检查 13 个场景和告警 JSON，其余两条运行离线回归；均不调用模型。去掉 `--dry-run` 后，`eval.run` 和 `eval.multi_run` 会运行已配置的模型。两入口共享同一个评分器和实验驱动器；评测调用 `run(evaluation=True)`，关闭记忆读写、通知、真实处置和发布。

## 固定观测快照

通过 `AIOPS_EVAL_OBSERVATIONS_PATH` 指定观测 JSON。键采用以下规则：

```python
json.dumps({"source": source, "target": target, "query": query},
           sort_keys=True, ensure_ascii=False)
```

例如，下面仅说明数据格式，不是实测结果：

```json
{
  "{\"query\": \"\", \"source\": \"status\", \"target\": \"recommendation\"}": {
    "status": "completed",
    "exit_code": 0,
    "stdout": "固定保存的 docker inspect 结果",
    "stderr": ""
  }
}
```

实验启动时读取并固定该快照，每次调用传入独立副本。未配置快照或请求没有对应记录时，工具返回 `evaluation_observation_missing`，不回退读取实时服务，也不生成成功数据。manifest 保存原始快照文件的 SHA-256；服务环境标识由 `--environment-id` 记录。该参数只是身份记录，不执行实时服务重置。

## 可信修复策略

通过 `AIOPS_VERIFICATION_POLICY_PATH` 指定操作方提供的 JSON 策略；路径不来自模型输出。字段与 `VerificationPolicy` 一致：

| 字段 | 内容 |
|---|---|
| `repo` | 本地 Git 夹具仓库，路径相对策略文件或为绝对路径 |
| `base_commit` | 固定的完整 40 位 Git SHA |
| `target_test_ids` | 本次故障对应的可信 pytest node ID 列表 |
| `allowed_paths` | 允许修改的生产代码路径或模式 |
| `test_paths` | 可信测试目录，默认 `tests` |
| `python_executable` | 安装了夹具依赖的 Python，可省略使用当前解释器 |
| `timeout_s` | 单个验证命令时限，仍受任务总时限约束 |

manifest 保存策略文件 SHA-256 和基线 commit，实验内复用启动时加载的策略。当前命令入口一次实验使用一份策略；不同故障的目标测试不同，应使用 `--only` 运行匹配场景并分别配置策略，不把一个目标测试套用到所有故障上。

没有配置可信策略时，修复结果保持未验证。模型返回 `verified=true`、伪造测试日志或非空 PR URL 都不会获得成功分数。

## PR 与修复是两个结果

独立验证成功、发布关闭时，编排结果可以是 `code_fix_verified`。原始 `expected.json` 中要求 `code_fix_pr` 的场景仍然要求真实发布证据；本阶段未放宽这些标签。因此默认关闭发布的离线实验中，这些 PR 路由检查不会通过。这是尚未完成该条件，不应改写成“全部场景通过”。

修复通过必须具有基线 commit、补丁 SHA-256、验证提交和报告路径。PR 发布还需独立发布结果，且 PR head 等于已验证提交。评测整体正确性、修复成功率和 PR 成功率分别记录。

## 分母与成本

- 缺标签是 `not_applicable`，不进入对应准确率分母。
- 有标签但结果缺失是 `unknown`，保留在分母中，另报未知次数。
- `fix_success_rate` 以预期需要成功修复的任务为分母；`triggered_fix_success_rate` 另报已经触发修复后的条件成功率。
- s8 明确允许低置信度导致未尝试修复。其他缺失状态不能简单转换为 `false`。
- s5 的前置任务和重复告警共享一个去重字典；不同轮次重新创建。前置任务单独存一行，计入总成本，不混入目标场景准确率。
- 费用优先读取任务级 `task_cost_usd`，包括诊断、重试和修复。该字段显式为空时，不回退到仅诊断费用。只有旧报告缺少任务字段时才兼容旧费用键。
- 费用缺失、NaN、无穷值或负值均不当成零。报告同时给出已知费用小计和未知次数；部分未知任务已知的消耗仍计入小计，存在未知时总费用保持空值。
- `total_latency_s` 使用编排器记录的完整生命周期耗时。这里称处理耗时，不当作线上故障恢复 MTTR。

## 产物与可比性

每次实验独立保存到 `reports/experiment_<时间>_<随机ID>/`：

- `manifest.json`：模型、代码与 Skill 哈希、告警与标签、预算、依赖版本、观测快照、验证策略和空记忆状态。
- `multi_run_*.jsonl`：每次目标运行、前置运行的结果；成功、失败和取消都及时追加。
- `metrics.json`：当前实验的汇总；取消后的部分运行也保留汇总。

不再按同一模型、同一天自动合并。聚合器拒绝混合不同 manifest 或旧评分版本的记录；旧结果需要保留原口径，不能与本次分数直接比较。真实环境、真实模型调用和本地模拟分别标注，离线测试通过不等于线上环境验收通过。
