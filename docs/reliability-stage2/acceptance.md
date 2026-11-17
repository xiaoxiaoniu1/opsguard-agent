# 第二阶段验收记录

## 实际结果

- Python 3.11.15 与 3.14.5：分别 131 项 pytest 测试通过，另有 18 项参数子测试通过。
- 个人仓 Python 3.11.15：pytest 131 项通过；unittest 126 项通过；语法检查通过。
- 13 个历史场景仅完成数据结构 dry-run 校验；没有宣称真实模型跑分或所有 PR 场景通过。
- 原有 12 项 SDK 测试保留。实际本地 Git/pytest 验证包括目标红转绿、旧失败保留、新回归拒绝、报告/执行状态异常拒绝。
- 离线演示保存报告、工具轨迹、补丁、验证提交及测试证据；模型响应和观测明确标为模拟。
- 参考源码的导入文件哈希核对一致；个人原 main 历史保留，改造位于 codex/reliability-stage2。

## 验收范围

C1–C8 均完成对应本地验收。源码来源见 reference_manifest.json；环境、命令结果与演示路径见 validation.json。真实 LLM、Docker/Kubernetes 故障、Milvus 和 GitHub 发布尚未实测；目录/进程分离与工具权限不等于 OS 沙箱。

## 继续使用

从本仓根目录执行 `.venv/bin/python -m agent.demo --output runs/offline-demo` 可生成新的独立演示记录。真实任务需要操作方提供固定 Git 基线、目标回归测试、可修改范围和模型配置。
