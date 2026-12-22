---
name: resource-cpu
description: CPU 饱和或请求变慢时，对照流量、单请求延迟、发版和调用次数，区分容量不足、代码热点与依赖变慢。
---

# CPU 与请求延迟

## ① 必查证据链

将 `<svc>` 换成待查服务，逐条调用 `mcp__ops__observe`。先对齐调用速率、CPU 和延迟的时间窗，再核对发版与请求日志。

```jsonl
{"source": "metrics", "target": "<svc>", "query": "sum(rate(traces_span_metrics_calls_total{service_name=\"<svc>\"}[5m]))"}
{"source": "metrics", "target": "<svc>", "query": "process_cpu_utilization_ratio{service_name=\"<svc>\"}[10m]"}
{"source": "metrics", "target": "<svc>", "query": "histogram_quantile(0.99, sum by (le) (rate(traces_span_metrics_duration_milliseconds_bucket{service_name=\"<svc>\"}[5m])))"}
{"source": "deploys", "target": "<svc>", "query": ""}
{"source": "logs", "target": "<svc>", "query": ""}
{"source": "traces", "target": "<svc>", "query": ""}
```

CPU 为空时按运行时改查 jvm_cpu_recent_utilization_ratio 或 process_runtime_cpython_cpu_utilization_ratio。直方图为空时查慢 Span 和请求日志。Span 调用数可能随单请求子调用增加，用入口日志核实流量。各指标只与自身 baseline 比较，单点无基线时不推断变化方向。

## ② 正常态基线与故障特征

| 正常态基线 | 故障特征 | 决策 |
| --- | --- | --- |
| 单请求耗时稳定 | 请求量成倍增长、CPU 接近上限，单请求 P99 仍在基线范围 | resource，online_op，建议扩容或限流 |
| 请求量、每请求查询次数稳定 | 流量持平，发版后 CPU 与延迟陡升，日志显示每项重复查库 | deploy_regression，code_fix，引用新增重复调用和版本 |
| 下游耗时平稳 | 本地 CPU 变化小，下游率先变慢 | 查依赖日志与调用链，定位失败跳 |

## ③ 缺证据降级规则

关键指标 unavailable 且无替代证据、发版与故障时间冲突或无法区分流量和单请求成本时，设 confidence < 0.6，列出冲突并转人工。未定位时 suspect_service 填 unknown，不直接扩容告警服务。
