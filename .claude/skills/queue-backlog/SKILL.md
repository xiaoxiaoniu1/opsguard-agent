---
name: queue-backlog
description: Kafka 消费延迟或积压增长时，核对生产与消费速率、消费者健康、异常日志和发布记录。
---

# 队列积压

## ① 必查证据链

从告警标签取得主题和消费组，确认消费服务后替换 `<topic>` 和 `<consumer>`。逐条调用 `mcp__ops__observe`，勿直接扩容发出告警的 broker。

```jsonl
{"source": "metrics", "target": "<consumer>", "query": "kafka_consumer_records_lag{service_name=\"<consumer>\",topic=\"<topic>\"}[10m]"}
{"source": "metrics", "target": "kafka", "query": "sum(rate(kafka_messages_in_total{topic=\"<topic>\"}[5m]))"}
{"source": "metrics", "target": "<consumer>", "query": "sum(rate(kafka_consumer_records_consumed_total{service_name=\"<consumer>\",topic=\"<topic>\"}[5m]))"}
{"source": "status", "target": "<consumer>", "query": ""}
{"source": "logs", "target": "<consumer>", "query": ""}
{"source": "deploys", "target": "<consumer>", "query": ""}
```

先看 lag 变化，再比较同一主题、同一时间窗的生产和消费速率。若服务聚合了多个消费组，先核对分组和位点，避免把重复消费计入吞吐。lag 为空时查位点日志，状态为空时查心跳、重平衡与重试记录。核对异常首次出现时间与发版时间。

## ② 正常态基线与故障特征

| 正常态基线 | 故障特征 | 决策 |
| --- | --- | --- |
| 收发大致平衡，短暂积压会回落 | 生产速率显著上升，消费仍在正常范围，副本健康且无重复异常 | online_op，建议扩容无状态消费者，交人工确认分区与并发上限 |
| 同类消息可正常解析 | 发版后持续反序列化失败，消费下降，位点停滞 | code_fix，定位消费服务及失败处理逻辑 |
| 下游写入及时 | 消费线程反复等待同一依赖 | 查该依赖的调用链和日志后再定位，禁止直接重启 broker |

## ③ 缺证据降级规则

只有积压量、关键日志或变更记录为 unavailable，或速率与日志矛盾且无法解释时，设 confidence < 0.6，列出缺失项并转人工。未定位时 suspect_service 填 unknown，不照抄告警 service。
