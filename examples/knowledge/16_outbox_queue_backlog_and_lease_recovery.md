# [MQ-01] 本地消息表 Outbox 积压、行锁异步队列延迟与断点恢复排障手册

当故障单已创建但飞书告警迟迟未收到，或异步诊断任务长时间停留在 `queued / running` 状态不推进时，按 **Transactional Outbox 投递器状态**、**Worker 消费并发度与事务外模型耗时**、**进程重启残留任务断点恢复**逐项核查。

## 一、队列水位与悬挂任务 SQL 诊断

1. 核查诊断任务各状态分布及最老排队/运行时长：
```sql
SELECT state, COUNT(*) AS total,
       MIN(created_at) AS oldest_task_time
FROM tasks
GROUP BY state;
```
2. 核查本地消息表（Outbox / `alert_outbox`）待发送积压、重试次数与最近一次下游错误摘要：
```sql
SELECT status, COUNT(*) AS count, MAX(attempts) AS max_attempts
FROM alert_outbox
GROUP BY status;
```

## 二、常见积压根因与恢复 SOP

1. **Outbox 飞书告警积压（`pending / failed` 持续增长）**：
   - 检查 `FEISHU_WEBHOOK_URL` 连通性、DNS 解析及飞书机器人频率限制（飞书自定义机器人默认限频每分钟 100 条 / 每秒 5 条，突发故障风暴若未经过 Redis `SET NX EX` 防抖去重直接轰炸 Webhook 会收到 HTTP 429 或错误码 `11232`）。
   - 确认开启了同故障窗口告警防抖，待限流窗口恢复后 Outbox 后台投递协程会自动按指数退避补发，保障故障落库与告警通知最终一致。
2. **任务长期卡在 `running`（Worker 进程被 OOMKilled 或宿主机重启中断）**：
   - 检查 `task_checkpoints` 步骤检查点表确认该任务已完成到哪一个 LangGraph 节点（如 `denoise_and_route` 已完成，卡在子 Agent 阶段）。
   - 服务重启时自动触发中断恢复机制：拥有有效检查点的任务从上次保存的步骤检查点断点续跑（跳过已完成的去重和子图步骤，避免重复消耗 Token），超出最大重试预算的任务标记为 `failed` 并记录可观测原因，同时允许前端 SSE 通过 `Last-Event-ID` 无缝补齐历史进度事件。
3. **`queued` 排队增长过快而数据库连接正常**：
   - 检查大模型上游 API 延迟（`MODEL_TIMEOUT` 是否设置过长导致全部 Worker 线程都在等待慢响应），可在不超过上游 RPM 配额前提下调大 `AGENT_WORKER_COUNT`，并确保大模型调用 100% 位于数据库事务之外，绝不阻塞入队与状态查询请求。
