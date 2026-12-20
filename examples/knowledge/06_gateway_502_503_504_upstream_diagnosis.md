# [HTTP-01] 网关 502 / 503 / 504 Upstream 链路对齐与超时排障手册

按请求 ID 对齐网关和上游日志，确认状态码由哪一层返回。当 Nginx、Envoy、ALB 或 Kubernetes Ingress 出现 `502 Bad Gateway`、`503 Service Unavailable` 或 `504 Gateway Timeout` 告警时，严禁未经核对直接重启网关，必须先通过 `X-Request-ID` 与 `upstream_status / upstream_response_time` 锁定断点位置。

## 一、三类状态码的精确边界与日志特征

1. **`502 Bad Gateway`（网关拿到了无效响应或 TCP 连接被上游异常断开）**：
   - Nginx `error.log` 报 `connect() failed (111: Connection refused) while connecting to upstream`：上游容器进程崩溃、端口未监听或绑定在 `127.0.0.1` 而非 `0.0.0.0`。
   - Nginx `error.log` 报 `upstream prematurely closed connection while reading response header from upstream`：
     - 情况 A：上游进程在处理请求中途触发 `OOMKilled` 或 `SIGSEGV` 段错误退出；
     - 情况 B：**HTTP Keep-Alive 空闲连接竞态（高频隐蔽故障）**——网关连接池复用了空闲连接发送请求的同时，上游 Uvicorn / Gunicorn / Go HTTP Server 恰好到达 `keep-alive timeout` 发送 `FIN/RST` 关闭连接。
2. **`503 Service Unavailable`（无可用上游实例或主动限流熔断）**：
   - K8s Service `Endpoints` 列表为空（所有 Pod 就绪探针 `ReadinessProbe` 失败被摘除流量）；
   - 或网关 / 应用安全护栏触发了滑动窗口速率限制、并发连接上限或紧急熔断开关。
3. **`504 Gateway Timeout`（连接已建立，但上游在网关读超时前未返回首包或完整响应）**：
   - `upstream_response_time` 紧贴网关 `proxy_read_timeout`（如恰好 `60.001s`）；常见于同步等待大模型长推理、慢 SQL 或死锁。

## 二、标准排查与修复清单

1. **对齐网关与上游超时配置（消除 Keep-Alive 502 闪断）**：
   - 确保**上游应用 `timeout_keep_alive` 大于网关 `keepalive_timeout`**（例如网关设 `60s`，上游 Uvicorn `--timeout-keep-alive 75`），且网关开启 `proxy_next_upstream error timeout http_502 non_idempotent`（仅对幂等请求自动重试）。
2. **SSE 流式接口（`text/event-stream`）专项检查**：
   - 流式输出接口必须在响应头携带 `X-Accel-Buffering: no` 与 `Cache-Control: no-store`，防止 Nginx 缓冲整个流导致前端迟迟收不到首包并触发空闲超时，同时对长耗时流发送周期性 SSE 注释心跳 `: ping\n\n`。
3. **长耗时排障任务异步化**：
   - 耗时超过 10 秒的多智能体诊断任务严禁阻塞在同步 HTTP 请求内，应采用 `202 Accepted` 异步入队 + `GET /tasks/{id}/events`（支持 `Last-Event-ID` 断线续读）架构彻底根除网关 504。
