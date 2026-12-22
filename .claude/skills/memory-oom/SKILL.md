---
name: memory-oom
description: 工作集持续增长、OOM 或频繁重启时，核对回收后水位、负载、退出原因和发布记录。
---

# 内存增长与 OOM

## ① 必查证据链

用待查服务替换 `<svc>`，逐条调用 `mcp__ops__observe`。对齐同一实例的内存曲线、回收日志、退出时间和发布记录。

```jsonl
{"source": "metrics", "target": "<svc>", "query": "container_memory_working_set_bytes{pod=~\".*<svc>.*\"}[30m]"}
{"source": "metrics", "target": "<svc>", "query": "jvm_memory_used_bytes{service_name=\"<svc>\"}[30m]"}
{"source": "metrics", "target": "<svc>", "query": "sum(rate(traces_span_metrics_calls_total{service_name=\"<svc>\"}[5m]))"}
{"source": "status", "target": "<svc>", "query": ""}
{"source": "logs", "target": "<svc>", "query": ""}
{"source": "deploys", "target": "<svc>", "query": ""}
```

仅当工作集为空且服务运行在 JVM 上时查第二条。单个五分钟调用速率不能说明负载趋势，需对照同期基线。状态缺少 OOMKilled 时，查退出前后的分配失败、缓存大小和回收日志。重启本身无法证明 OOM。

## ② 正常态基线与故障特征

| 正常态基线 | 故障特征 | 决策 |
| --- | --- | --- |
| 回收后低点稳定 | 流量增长，内存随并发升降，触达容量上限 | resource，online_op，评估限流或扩容 |
| 同等负载下内存可回落 | 新发版后回收低点持续上移，日志证实缓存无界增长 | deploy_regression，code_fix，引用版本和增长对象 |
| 同等负载与工作集下运行稳定 | 资源上限下调后反复 OOM | config，online_op，建议人工核对并恢复配额 |

## ③ 缺证据降级规则

关键观测 unavailable 且无替代证据、退出原因与曲线矛盾或仅有一次峰值时，设 confidence < 0.6，列明缺失时间窗并转人工。未定位时 suspect_service 填 unknown，不凭告警 service 判定泄漏。
