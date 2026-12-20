# [ASYNC-01] FastAPI 异步事件循环阻塞与 Uvicorn Worker 假死排障手册

当 FastAPI / Starlette 服务 CPU 占用并不高（单核 100% 或整体偏低）、内存未见异常，但连最轻量的 `/health` 健康探针端点响应时间都飙升到数秒甚至超时，而进程并未崩溃退出时，首要怀疑 **`async def` 协程路由内混入了同步阻塞调用，卡死了 Python `asyncio` 主事件循环**。

## 一、核心症状与快速定位

1. **典型现象对比**：
   - `/health` 为纯内存返回 `{"status": "ok"}`，正常延迟 `< 2ms`；一旦与某个业务请求并发时 `/health` 延迟同步飙到 `2s～30s`，说明同一个 Uvicorn Worker 进程的事件循环被单次长阻塞回调独占。
2. **定位阻塞调用点**：
   - 启动或预发环境开启 `PYTHONASYNCIODEBUG=1`，设置 `asyncio.get_running_loop().slow_callback_duration = 0.1`，日志将直接打印耗时超过 100ms 的协程堆栈文件名与行号。
   - 在线上容器内使用非侵入式采样工具 `py-spy dump --pid <uvicorn_pid>`，观察主线程当前停留在哪个 C 扩展或同步 socket 调用上。

## 二、常见代码反模式与正确改法

1. **在 `async def` 中调用同步 HTTP / 数据库 SDK**：
   - 反模式：在 `async def` 路由中直接调用 `requests.post(...)`、同步 `openai.OpenAI()`、同步 `psycopg.connect()`、同步 `redis.Redis()` 或 `time.sleep()`。这会挂起整个 OS 线程，导致同 Worker 上所有其他并发协程和 SSE 心跳全部冻结。
   - **修复方案**：改用真正的异步客户端（`httpx.AsyncClient`、`AsyncOpenAI`、`psycopg.AsyncConnectionPool`、`redis.asyncio`、`await asyncio.sleep()`），或者将无法异步化的遗留函数放到路由定义为普通 `def`（FastAPI 会自动放入 AnyIO 线程池）及显式调用 `await asyncio.to_thread(sync_fn, *args)`。
2. **在 `async def` 中直接运行 ONNX / CPU 密集推理或大型正则清洗**：
   - 例如 `onnxruntime.InferenceSession.run()`（BGE Embedding / Cross-Encoder Reranker）或百兆日志解析在主事件循环直接执行，单次 CPU 计算 300ms～1s 会直接卡住同进程所有 SSE 流与探针响应。
   - **修复方案**：CPU 密集计算必须通过 `await asyncio.to_thread(...)` 或独立后台 Worker 队列/进程池隔离，避免阻塞网关 I/O 事件循环。
3. **AnyIO 默认线程池耗尽**：
   - 普通同步 `def` 路由共享默认 40 线程的 AnyIO Limiter；若同步接口内发生外部慢下游超时（如 timeout=60s），40 个并发请求即可占满线程池导致后续所有同步路由排队饥饿。必须为所有外部调用显式收紧 `connect/read timeout`（如 `3s～10s`）。
