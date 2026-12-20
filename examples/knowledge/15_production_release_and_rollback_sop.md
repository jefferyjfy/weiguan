# [SOP-ROLLBACK-01] 线上服务发布异常止血、数据库迁移兼容与快速回滚 SOP

线上发布或灰度放量期间，一旦监控告警出现核心接口 5xx 错误率突破 `1%`、P99 延迟翻倍、队列死信激增或数据库锁等待飙升，**第一原则是“先止血回滚恢复业务，后保留现场定位根因”**，严禁在线上故障扩大期尝试“再改一行代码热修重发”。

## 一、黄金 5 分钟分级止血流程

1. **第 1 分钟：确认变更关联与冻结发布**
   - 核对故障起始时间戳与最近 30 分钟内的代码发布（`git log -n 5`）、配置中心推送、特性开关（Feature Flag）或数据库 DDL 变更是否吻合；立即暂停滚动发布流水线防止异常版本继续覆盖健康副本。
2. **第 2 分钟：保留崩溃现场（非阻塞取证）**
   - 在销毁异常 Pod 前，先导出至少 1 个故障实例的最近日志、线程栈与指标快照归档备查：
```bash
kubectl logs <canary-pod> -n <ns> --tail=500 > /tmp/incident_pod.log
kubectl describe pod <canary-pod> -n <ns> >> /tmp/incident_pod_desc.txt
```
3. **第 3～5 分钟：执行一键流量切回或镜像回滚**
   - 若为特性开关触发：立即关闭对应开关（秒级生效）。
   - 若为代码/镜像版本触发：执行 Kubernetes Deployment 回滚并观察就绪探针恢复：
```bash
kubectl rollout undo deployment/<service-name> -n <ns>
kubectl rollout status deployment/<service-name> -n <ns> --timeout=120s
```
   - Docker Compose 单机/边缘环境：切回上一稳定镜像 Tag 执行 `docker compose up -d --no-deps <service>`。

## 二、含数据库 Schema 变更（DDL）的安全回滚红线

1. **Expand-and-Contract（先扩后缩）向后兼容铁律**：
   - 任何线上发布严禁在同一版本同时执行“代码改字段 + 数据库删旧列/重命名列（`DROP COLUMN` / `RENAME COLUMN`）”，否则应用镜像一旦回滚，旧版代码查询已删字段会引发全站 100% 崩溃！
   - 正确拆解：① V1 新增可空列或带默认值列（不锁表），双写兼容；② V2 存量回填并切读新列（此时仍可随时无损回滚到 V1）；③ 观察稳定一个周期后在 V3 下线旧列代码并清理字段。
2. **回滚后复查确认（闭环验收）**：
   - 回滚完成后必须连续观察 10 分钟健康探针成功率、错误日志增速、PostgreSQL 活跃连接水位与 Outbox 消息积压归零，确认恢复后生成事故复盘单沉淀至长期经验库。
