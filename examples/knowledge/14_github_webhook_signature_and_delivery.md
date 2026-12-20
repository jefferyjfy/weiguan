# [WEBHOOK-01] GitHub Webhook 验签失败（401/403）、投递超时与幂等重放排障手册

当 GitHub Actions / Repository Webhook 触发自动故障诊断失败（GitHub `Recent Deliveries` 显示红叉 `401`、`403`、`422`、`500` 或 `timed out`）时，围绕 **HMAC-SHA256 原始字节验签**、**10 秒硬超时异步入队**与 **`X-GitHub-Delivery` 幂等防重**三项核心契约核查。

## 一、HMAC-SHA256 验签失败（401 / 403）三大高频原因

1. **对反序列化后再 `json.dumps()` 的字符串计算 HMAC（头号踩坑点）**：
   - GitHub 的 `X-Hub-Signature-256: sha256=<hex>` 是对 HTTP 请求体**原始未修改字节流（`await request.body()`）** 使用 `WEBHOOK_SECRET` 计算的 HMAC-SHA256。
   - 若先用 Pydantic / `request.json()` 解析再重新序列化，空格、字段顺序或 Unicode 转义只要差 1 个字节，签名必然不匹配！必须直接对 `raw_body: bytes` 调用 `hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()` 并使用 **`hmac.compare_digest`** 防时序攻击比对。
2. **密钥首尾混入换行符或代理网关改写了请求体编码**：
   - 检查环境变量或 Kubernetes Secret base64 注入时是否带入了末尾 `\n`（`echo "secret" | base64` 会把换行符一起编码，应使用 `echo -n` 或读取后 `.strip()`）。
3. **`Content-Type` 配置成了 `application/x-www-form-urlencoded`**：
   - GitHub Webhook 新建时默认可能是表单编码 `payload=...`，服务端按 JSON 解析会报 `422/400`；需在 GitHub Webhook 设置中确认 `Content type` 为 `application/json`。

## 二、投递超时（10 秒硬限制）与重试防重标准处理

1. **严禁在 Webhook HTTP 处理函数内同步调用大模型诊断**：
   - GitHub Webhook 投递超时硬上限仅 **10 秒**；若在请求内同步拉取全量构建日志并跑多轮 Agent 排查，必然触发 GitHub 侧超时断连与重复重推。
   - **架构规范**：Webhook 路由仅做 **① `X-Hub-Signature-256` 常量时间验签 → ② 基于 Redis / 数据库 `X-GitHub-Delivery` UUID 幂等防重 → ③ 写入异步任务队列立即返回 `202 Accepted`**（全程耗时 `< 30ms`）。
2. **手动重放（Redeliver）排障步骤**：
   - 修复密钥或网关转发后，可在 GitHub 仓库 `Settings -> Webhooks -> Recent Deliveries` 点击失败事件的 `Redeliver`，核对服务端审计日志是否命中同一个 `X-GitHub-Delivery` 或成功入队生成 `task_id`。
