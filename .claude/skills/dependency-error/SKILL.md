---
name: dependency-error
description: 服务 5xx 或下游调用失败时，通过 Jaeger 父子 Span、日志和变更证据区分本地回归与依赖异常。
---

# 依赖故障与 5xx

## ① 必查证据链

以告警发起方 `<svc>` 为入口，逐条调用 `mcp__ops__observe`。用失败 Span 所属服务替换 `<hop>`，仅查日志或变更记录中出现的 `<flag>`。

```jsonl
{"source": "traces", "target": "<svc>", "query": ""}
{"source": "metrics", "target": "<svc>", "query": "sum(rate(http_requests_total{service_name=\"<svc>\",status=~\"5..\"}[5m]))"}
{"source": "logs", "target": "<hop>", "query": ""}
{"source": "flags", "target": "<hop>", "query": "<flag>"}
{"source": "deploys", "target": "<hop>", "query": ""}
{"source": "status", "target": "<hop>", "query": ""}
```

沿父子 Span 核对 `error=true` 的服务、操作和日志，区分原始异常与上游转发。链路为空时，先查入口日志，再按其中的依赖名查下游日志。第二条查询给出每秒 5xx 请求数，计算错误占比还需要同期总请求速率。缺少开关名时跳过 flags，核对发布与实例状态。

## ② 正常态基线与故障特征

| 正常态基线 | 故障特征 | 决策 |
| --- | --- | --- |
| 下游调用正常，故障开关关闭 | 下游服务端 Span 首先失败，其日志与开关启用时间吻合 | 开关变更引发故障时填 config，suspect_service 填下游，online_op 建议人工恢复配置 |
| 入口逻辑稳定 | 入口新发版后本地处理抛出异常，子调用成功 | deploy_regression，code_fix，引用本地失败操作和版本 |
| 失败率稳定，偶有慢请求 | 只有上游超时或单个慢 Span | 继续核对下游状态和同期错误，不能仅凭最大耗时定位 |

## ③ 缺证据降级规则

链路和替代日志均为 unavailable、失败跳无法确认或证据冲突时，设 confidence < 0.6，列出待补的链路和日志并转人工。未定位时 suspect_service 填 unknown，不照抄告警 service。
