# [MEM-01] Docker 与 Kubernetes 容器 OOMKilled（Exit Code 137）排障手册

对齐进程退出时间、容器内存上限和当时的内存使用记录。当容器以 `Exit Code 137`（`128 + SIGKILL 9`）突然终止、`kubectl describe pod` 显示 `Last State: Terminated / Reason: OOMKilled` 时，必须先区分是**容器触达自身 Cgroup `memory.limits`** 还是**宿主机物理内存耗尽触发内核全局 OOM Killer**。

## 一、精确取证步骤

1. 核查 Pod 状态与重启历史：
```bash
kubectl describe pod <pod-name> -n <namespace>
kubectl logs <pod-name> -n <namespace> --previous --tail=200
```
2. 登录所在宿主机节点核查内核 OOM 日志，确认被杀进程的 `anon-rss`（匿名堆内存）与 `shmem-rss`、`file-rss` 占比：
```bash
dmesg -T | grep -E -i "oom|killed process|memory cgroup out of memory" | tail -n 30
```
3. 查看容器当前 Cgroup v2 内存水位明细（区分真实堆内存与 Page Cache）：
```bash
cat /sys/fs/cgroup/memory.current
cat /sys/fs/cgroup/memory.max
grep -E "anon|file|slab" /sys/fs/cgroup/memory.stat
```

## 二、常见语言与组件 OOM 根因治理

1. **多 Worker 进程 × 本地模型权重重复加载（AI Agent 服务头号杀手）**：
   - 使用 `gunicorn -w 4` 或 `uvicorn --workers 4` 启动服务，每个子进程各自加载一份 ONNX Embedding + Cross-Encoder Reranker 模型（单份 400MB～1.2GB），4 个进程瞬间吃掉 4GB+ 触发 Cgroup OOMKilled。
   - **修复方案**：控制单容器 Worker 数量并严格按 `Worker 数 × (基础常驻 + 模型峰值 + 单并发缓冲)` 设定 K8s `resources.limits.memory`，或将重型推理抽离至独立共享推理服务。
2. **超大日志/文件一次性读入内存做正则与字符串拼接**：
   - 对数百 MB 构建日志直接 `.read()` 并多次复制字符串列表导致瞬时峰值翻 3～5 倍。
   - **修复方案**：在入口设置字节上限门禁（如 `MAX_CI_LOG_CHARS` / 尾部有界 `seek` 读取最后 16KB～2MB），流式分块解析。
3. **JVM / Node.js / Go 运行时未感知容器内存上限**：
   - Java 需显式配置 `-XX:MaxRAMPercentage=75.0`（预留 25% 给堆外 DirectBuffer、Metaspace 与线程栈），切勿让 `-Xmx` 贴近容器 `limits.memory` 的 100%；
   - Node.js 构建或服务需配置 `NODE_OPTIONS="--max-old-space-size=1536"` 低于容器内存限制；
   - Go 1.19+ 建议配置 `GOMEMLIMIT` 为容器内存上限的 80%～85%，触发积极 GC 避免突发分配越界。
