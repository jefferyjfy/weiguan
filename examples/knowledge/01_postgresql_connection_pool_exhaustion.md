# [DB-01] PostgreSQL 与 MySQL 数据库连接池耗尽排障手册

核对同一请求的数据库连接耗时、连接池占用和等待数。当 PostgreSQL、MySQL 或应用层连接池（psycopg_pool、SQLAlchemy QueuePool、HikariCP、PgBouncer）抛出 `PoolTimeout`、`QueuePool limit of size X overflow Y reached` 或 `FATAL: sorry, too many clients already` 时，优先区分**事务内调用外部慢接口导致连接被长时间霸占**、**连接未归还泄漏**与**慢 SQL 全表扫描堆积**三类根因。

## 一、现场快速取证命令与 SQL

1. 查看 PostgreSQL 当前连接状态分布与最长事务持续时间：
```sql
SELECT state, wait_event_type, wait_event, COUNT(*) AS conn_count,
       MAX(NOW() - xact_start) AS max_tx_age,
       MAX(NOW() - query_start) AS max_query_age
FROM pg_stat_activity
WHERE pid <> pg_backend_pid()
GROUP BY state, wait_event_type, wait_event
ORDER BY conn_count DESC;
```
2. 定位处于 `idle in transaction` 超过 10 秒的异常会话（典型特征：代码在数据库事务块内发起了远程 HTTP / 大模型 API 请求或等待外部锁）：
```sql
SELECT pid, usename, application_name, client_addr,
       NOW() - xact_start AS tx_duration,
       NOW() - state_change AS idle_in_tx_duration,
       LEFT(query, 200) AS last_query
FROM pg_stat_activity
WHERE state = 'idle in transaction'
  AND NOW() - xact_start > INTERVAL '10 seconds'
ORDER BY tx_duration DESC;
```

## 二、根因分类与处置动作

1. **`idle in transaction` 占比高（事务边界过大）**：
   - 检查后端代码是否在 `with conn.transaction():` 或 `@Transactional` 内部调用了大模型推理接口、第三方 Webhook 或对象存储上传。
   - **修复规范**：先提交短事务释放连接或采用 `SELECT ... FOR UPDATE SKIP LOCKED` 抢占任务并立即提交状态变更，**严格在数据库事务外执行耗时 RPC/LLM 调用**，完成后另开短事务写回检查点。
   - 兜底防护：在 PostgreSQL 实例或角色级设置 `SET idle_in_transaction_session_timeout = '30s';` 自动回收悬挂事务连接。
2. **`active` 连接全部卡在同一类慢查询**：
   - 通过 `EXPLAIN (ANALYZE, BUFFERS)` 检查是否因统计信息过期或隐式类型转换导致索引失效退化为 `Seq Scan`。
   - 临时止血可按 `pg_cancel_backend(pid)` 中断只读慢查询，严禁未经确认直接 `kill -9` 数据库进程。
3. **应用副本扩容后总连接数击穿 `max_connections`**：
   - 核算公式：`Pod 副本数 × Worker 进程数 × 每进程 max_pool_size` 必须小于数据库 `max_connections - superuser_reserved_connections` 的 80%。
   - 引入 PgBouncer `transaction` 池化模式收敛短事务连接，并确认若使用 `psycopg` Prepared Statements 需开启 PgBouncer 1.21+ `max_prepared_statements` 或在客户端设 `prepare_threshold=None`。
