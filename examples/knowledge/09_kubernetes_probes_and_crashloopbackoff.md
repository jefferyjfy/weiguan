# [K8S-01] Kubernetes 存活与就绪探针失败及 CrashLoopBackOff 排障手册

通过 `kubectl describe pod` 核对退出码、探针超时配置与前一周期容器崩溃日志。当 Pod 反复进入 `CrashLoopBackOff` 或流量无故抖动提示 `Unhealthy: Liveness/Readiness probe failed` 时，严禁盲目调大重试次数掩盖故障，必须先拆清**启动期慢加载被误杀**、**Liveness 探针误绑外部依赖引发雪崩重启**与**应用自身启动异常**。

## 一、三步诊断定位法

1. 查看 Events 事件序列与 `Last State` 退出码：
```bash
kubectl describe pod <pod-name> -n <namespace>
kubectl get events -n <namespace> --field-selector involvedObject.name=<pod-name> --sort-by='.lastTimestamp'
```
   - `Exit Code 1`：应用代码抛出未捕获异常（配置缺失、数据库迁移失败、端口冲突、模块导入错误），立刻执行 `kubectl logs <pod-name> --previous` 查看最后堆栈。
   - `Exit Code 137`：可能为 `OOMKilled`，也可能是 **`LivenessProbe` 失败后 Kubelet 发送 `SIGTERM` 等待 `terminationGracePeriodSeconds` 超时后强杀 `SIGKILL`**！两者必须在 `describe pod` 的 `Reason` 字段区分。
   - `Exit Code 143`：收到 `SIGTERM` 正常退出（探针失败重启、滚动缩容或宿主机驱逐）。

## 二、探针设计三大黄金准则（防雪崩铁律）

1. **冷启动加载模型/缓存慢的服务必须配置 `startupProbe`**：
   - AI / 模型服务加载 ONNX 权重或预热分词器可能耗时 15～40 秒；若未配 `startupProbe` 且 `livenessProbe.initialDelaySeconds` 过短，容器会在启动完成前被 Kubelet 无限循环杀死。
   - 配置 `startupProbe`（例如 `periodSeconds: 3, failureThreshold: 30` 给足 90 秒启动窗口），启动成功后再移交 `livenessProbe` 接管。
2. **`livenessProbe` 严禁检查外部数据库 / Redis / 下游微服务连通性**：
   - **惨痛事故教训**：若 `/healthz/live` 内执行 `SELECT 1` 查 PostgreSQL，一旦数据库瞬时抖动 3 秒，集群内所有应用 Pod 的 `livenessProbe` 会同时失败并**集体重启**，引发连接风暴彻底压死刚恢复的数据库！
   - **正确分工**：
     - `livenessProbe`（存活探针）：仅检查本进程事件循环未死锁、核心工作线程存活（失败动作是**重启容器**）；
     - `readinessProbe`（就绪探针）：检查本地模型初始化完成及关键依赖可服务（失败动作是**从 Service Endpoints 临时摘流而不杀进程**）。
3. **探针 `timeoutSeconds` 默认仅为 `1` 秒**：
   - Kubernetes 默认 `timeoutSeconds: 1`！Python 服务在 GC 或轻度 CPU 波峰下偶发响应 1.2 秒即判失败，生产环境建议显式设置 `timeoutSeconds: 3`、`failureThreshold: 3`。
