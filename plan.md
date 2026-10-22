# AIOps 第一轮核心编码方案

版本：2026-10-13。状态：四份文件已确认；2026-10-22 执行封装、12项模拟行为测试及语法检查已在服务器通过，学习者理解检查待完成。接口和设计保持原批准版本。

## Architecture overview

仅实现一个薄封装，保持原文的 Claude Agent SDK 路线：

```text
执行请求 + SDK options + 外层超时
                  ↓
              run_sdk
                  ↓
         SDK query 异步消息流
                  ↓
   识别 ResultMessage / 超时 / 执行错误
                  ↓
      返回统一的执行结果字典
```

本轮不实现诊断业务、代码修复、容器操作、MCP 或 Skill 加载。测试只替换 SDK 的 query 消息流，不额外设计可切换引擎或模拟运行平台。

## Requirement mapping

| Requirement | Owning component | Design mechanism |
|---|---|---|
| F1 | 执行封装 | 一个异步函数，返回固定字段的字典 |
| F2 | 执行封装 | 读取终态 ResultMessage；缺失统计保留 None 或空字典 |
| F3 | 执行封装 | 外层超时与异常转降级；不捕获外部取消 |
| F4 | SDK options 与执行封装 | options 原样传给 query，保留限制终止 subtype |
| F5 | 离线测试 | 用真实 SDK 类型构造消息，用标准测试工具替换 query |
| F6 | 学习记录与 Git 提交 | 说明消息流到结果的过程，保存验证命令与小提交 |

## Core data structures and interfaces

### 对外接口

```python
async def run_sdk(
    prompt: str,
    *,
    options: ClaudeAgentOptions,
    timeout_s: float,
) -> dict[str, Any]:
    ...
```

调用方创建 SDK options，明确 model、max_turns、max_budget_usd、工具权限和设置来源。封装负责收集与终止处理。本轮测试使用空工具列表和隔离设置；不启动真实 SDK 请求。

这是对作者长参数接口的教学简化：保留共用执行封装的职责，先把 options 作为整体传入；后续诊断与修复章节再决定各自的权限、hook、工作目录和提示词。不会重新写 tool-use 循环。

### 返回结果

| 字段 | 类型 | 约定 |
|---|---|---|
| raw | str 或 None | 终态结果文本 |
| structured | 任意对象或 None | SDK 提供的结构化输出，本轮不校验诊断 Schema |
| degraded | str 或 None | None 表示成功；其他值明确表示失败或未完成 |
| usage | dict | SDK 提供的终态统计；未提供时为空字典，不填零值冒充统计 |
| cost_usd | float 或 None | 实际由 SDK 返回的成本；缺失时为 None |
| num_turns | int 或 None | 实际由 SDK 返回的轮数；缺失时为 None |
| latency_s | float | 从调用开始到返回的非负墙钟耗时 |

状态规则：

1. subtype 为 success 且 is_error 为 false，才记为成功。
2. 非成功 subtype 原样保留为 degraded，例如 error_max_turns、error_max_budget_usd。
3. subtype 为 success 但 is_error 为 true，记为 result_error，不能误判成功。
4. 到达外层超时，记为 timeout。
5. 执行异常，记为 sdk_error 加异常类型；不把可能包含请求或凭证的完整异常文本写入结果。
6. 消息流结束却没有终态结果，记为 missing_result。
7. 外部取消继续向调用方传播，不转换成普通结果。

统计来自终态结果，不把中间消息的局部统计当作最终总用量。终态已提供的文本、结构化内容和统计在错误情况下也可保留，成功与否仍由状态字段判断。

## Module design

### 执行封装

**Responsibilities:** 创建结果初值，启动计时与外层超时，消费 query 的异步消息，收集终态结果，将运行失败转换为降级状态。

**Public interface:** run_sdk。

**Dependencies:** Python 标准库 asyncio/time/typing 与 claude-agent-sdk。模型客户端的真实执行与鉴权是后续集成验证条件，本轮不调用。

### 离线验证

**Responsibilities:** 验证统一结果、统计缺失、超时、SDK 错误、轮数/预算终止、空结果流和取消传播。

**Public interface:** 标准库 unittest 的测试发现命令。

**Dependencies:** unittest.IsolatedAsyncioTestCase、unittest.mock.patch、真实 SDK 的 ClaudeAgentOptions 和 ResultMessage。

通过 patch 替换执行模块中的 query；模拟函数必须返回异步迭代器，且接收 prompt/options。测试使用真实 ResultMessage 字段，而不是自行发明另一套消息格式。

### 学习记录

说明一次模拟请求怎样经过异步流和终态结果变成统一输出。记录实际执行的命令、输出和失败修正；模拟结果不写成真实模型实测。

## Module interactions

1. 调用方把 prompt/options/timeout_s 交给封装。
2. 封装在 asyncio.timeout 范围内遍历 query；本轮测试时 query 被替换为模拟流。
3. 非终态消息不驱动业务路由，终态结果提供文本和统计。
4. 封装整理状态并返回；外部取消由调用方继续处理。
5. 测试断言行为与需求一致，再保存学习解释和 Git 提交。

## File organization

```text
aiops-agent-learning/
├── requirements.txt             claude-agent-sdk==0.2.105
├── agent/
│   ├── __init__.py               包入口
│   └── core/
│       ├── __init__.py           包入口
│       └── sdk_runner.py         第一轮唯一运行模块
├── tests/
│   └── test_sdk_runner.py        离线行为验证
└── docs/
    └── 01-执行底座学习记录.md    解释与实际验证证据
```

虚拟环境使用项目内的 .venv，不修改服务器共享 Python 环境。task.md 与 checklist.md 已获确认；按用户要求逐个小步骤创建本轮文件。

## Technical decisions

| Decision | Choice | Reason |
|---|---|---|
| 框架 | 沿用 Claude Agent SDK query | 对齐原教程，避免换框架再学一套概念 |
| SDK 版本 | 首轮固定 0.2.105 | 原技术方案明确提到此版，已核对官方对应 tag 的消息与 options 类型 |
| 测试形式 | 标准库 unittest 和模拟异步流 | 无需 Docker、模型鉴权、GPU 或真实付费调用；不新增测试框架 |
| 数据结果 | 普通字典 | 对齐作者封装的结果形式，暂不引入下一章的业务 Schema |
| 配置组织 | 调用方传 options | 一轮只实现执行底座，避免过早复制完整配置系统 |
| 终止控制 | SDK 管轮数/预算，封装管外层超时 | 责任明确；模拟测试只证明传参与结果处理 |
| 统计 | 使用终态结果，缺失保持未知 | 防止重复累计和虚假的零成本记录 |
| 未完成与取消 | 空终态判失败，取消继续传播 | 不把消息流结束或外部停止误报为完成 |

暂不安装 Node、全局 Claude CLI、向量库或训练框架，也不改变 Docker 权限。首次真实调用另核对 SDK 附带客户端、服务器网络与模型鉴权，不凭当前 command -v 的结果断言必须额外安装所有客户端。

## Sources and verification boundary

- 原文：Agent 引擎深度解析及参考实现 agent/core/sdk_runner.py，参考提交 9e84c80bee0450570966ffc6a406d2eef9042dc6。
- [官方 Python SDK 文档](https://code.claude.com/docs/en/agent-sdk/python)：query 返回异步消息流、options 和结果类型。
- [官方 v0.2.105 类型定义](https://github.com/anthropics/claude-agent-sdk-python/blob/v0.2.105/src/claude_agent_sdk/types.py)：已读取 ResultMessage 的 subtype/is_error/usage/成本/结构化输出和限制配置。
- 2026-10-13 查询时官方最新 release 为 v0.2.165。本轮保持原教程版本；服务器已安装并成功导入 0.2.105，真实模型调用尚未验证。

## 方案自检

F1–F6 都有责任模块。运行模块仅依赖 SDK 和标准库，测试依赖运行模块，学习记录依赖实际验证，没有循环依赖。真实执行条件、模拟验证边界和与作者接口的简化区别已明确。
