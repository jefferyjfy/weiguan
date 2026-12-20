# [REDIS-01] Redis 内存打满（OOM command not allowed）与大 Key 排障手册

当业务报 `OOM command not allowed when used memory > 'maxmemory'`、Redis 写入延迟陡增或主从全量同步反复断连时，立即检查 `INFO memory` 内存结构、淘汰策略 `maxmemory-policy` 与百万级元素大 Key。

## 一、内存构成与淘汰状态诊断

1. 执行 `redis-cli INFO memory` 与 `INFO stats` 核查关键指标：
   - `used_memory_human` / `maxmemory_human`：确认是否已触顶（达到 100%）。
   - `mem_fragmentation_ratio`：若大于 `1.5`，说明存在大量内存碎片（常见于频繁修改不同长度 Value 或突发大批量过期删除）；若小于 `1.0` 说明已发生操作系统 Swap，必须立刻排查宿主机内存。
   - `maxmemory_policy`：若配置为 `noeviction`，内存触顶后所有写命令（`SET`、`LPUSH`、`XADD`、Lua 写脚本）均会直接报错拒绝；作为纯缓存实例应使用 `allkeys-lru` 或 `volatile-lfu`，作为幂等锁/防抖与限流混合实例应为所有 Key 强制绑定 `EX / PX` 过期时间并使用 `volatile-lru`。
   - `evicted_keys`：若短时间内飙升，说明容量不足或被异常未设 TTL 的流量灌满。

## 二、零阻塞大 Key 扫描与安全清理

1. **严禁在线上高峰期执行 `KEYS *`**：使用渐进式扫描定位异常前缀与大对象：
```bash
redis-cli --bigkeys -i 0.01
redis-cli --memkeys -i 0.01
```
2. 对可疑 Key 使用 `MEMORY USAGE <key>` 与 `OBJECT ENCODING <key>`、`TTL <key>` 检查字节体积与是否遗漏过期时间（`TTL = -1`）。
3. **安全删除红线**：
   - 对超过 1MB 的 String 或超过 10,000 个元素的 Hash / Set / List / ZSet，**严禁直接执行同步 `DEL`**（会阻塞 Redis 单线程主循环数百毫秒导致全站超时）。
   - 必须使用异步非阻塞释放命令 **`UNLINK <key>`**，或通过 `HSCAN / SSCAN / ZSCAN` 分批小步清理，并在 Redis 配置开启 `lazyfree-lazy-eviction yes` 与 `lazyfree-lazy-expire yes`。
