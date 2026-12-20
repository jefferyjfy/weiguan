# [PG-02] PostgreSQL 死锁（Deadlock Detected）与行锁阻塞排障手册

遇到 `ERROR: deadlock detected (SQLSTATE 40P01)` 或接口大面积卡在 `Lock / tuple`、`Lock / transactionid` 等待时，核对并发事务加锁顺序、外键关联表隐式加锁及批量更新排序规则。

## 一、阻塞链与死锁日志取证

1. 实时查询当前数据库中的锁阻塞树（谁阻塞了谁）：
```sql
SELECT blocked.pid AS blocked_pid,
       blocked.query AS blocked_query,
       NOW() - blocked.query_start AS blocked_duration,
       blocking.pid AS blocking_pid,
       blocking.state AS blocking_state,
       blocking.query AS blocking_query
FROM pg_stat_activity AS blocked
JOIN LATERAL unnest(pg_blocking_pids(blocked.pid)) AS blocker_pid ON TRUE
JOIN pg_stat_activity AS blocking ON blocking.pid = blocker_pid
ORDER BY blocked_duration DESC;
```
2. 核查 PostgreSQL 服务端日志中的 `DETAIL: Process A waits for ShareLock on transaction ...; blocked by process B` 完整环路，提取两个事务各自持有的主键行与执行语句。

## 二、高频触发场景与工程修复

1. **批量 `UPDATE / DELETE` 主键顺序不一致**：
   - 两个并发 Worker 同时执行批量状态更新，一个按 `[id=10, id=2]` 顺序更新，另一个按 `[id=2, id=10]` 更新，形成交叉等待死锁。
   - **修复方案**：在所有批量 `UPDATE ... WHERE id = ANY(%s)` 或循环更新前，**强制在应用层按主键字典序/升序排序**，消除环形锁依赖。
2. **异步任务抢占未使用 `SKIP LOCKED`**：
   - 多个 Worker 并发 `SELECT ... FROM tasks WHERE state = 'queued' ORDER BY created_at LIMIT 1 FOR UPDATE` 会排队争抢同一行队首记录。
   - **修复方案**：改为 `FOR UPDATE SKIP LOCKED`，使并发 Worker 跳过已锁定行无阻塞并行消费。
3. **主从外键表缺少子表索引或并发更新父表非唯一列**：
   - 删除或更新父表主键时，若子表外键列未建索引，会触发子表全表扫描与高粒度锁争用；必须为所有外键字段建立 B-Tree 索引。
4. **参数配置建议**：
   - 生产环境开启 `log_lock_waits = on`、`deadlock_timeout = '1s'` 与合理的 `lock_timeout = '5s'`，避免单条 DDL `ALTER TABLE` 获取 `AccessExclusiveLock` 阻塞后拖垮后续所有读写请求。
