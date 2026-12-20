# [DNS-01] DNS 解析失败（NXDOMAIN / EAI_AGAIN）与 K8s CoreDNS 排障手册

核对失败的主机名、解析耗时及同机其他请求的解析结果。当应用日志出现 `socket.gaierror: [Errno -2] Name or service not known`（`NXDOMAIN`）、`[Errno -3] Temporary failure in name resolution`（`EAI_AGAIN`）或 `dial tcp: lookup xxx on 10.96.0.10:53: i/o timeout` 时，按域名拼写与搜索域膨胀、CoreDNS 负载丢包、Conntrack 表满三步排查。

## 一、容器与宿主机现场诊断命令

1. 检查容器内 `/etc/resolv.conf` 配置的 `nameserver`、`search` 搜索域与 `options ndots`：
```bash
cat /etc/resolv.conf
dig +stats +time=2 +tries=1 <target-hostname>
getent hosts <target-hostname>
```
2. 对比指定 CoreDNS Pod IP 与外部公共/内网上游 DNS 的解析结果，区分是集群内 CoreDNS 异常还是上游权威 DNS 记录缺失：
```bash
kubectl -n kube-system get pods -l k8s-app=kube-dns -o wide
kubectl -n kube-system logs -l k8s-app=kube-dns --tail=100
```

## 二、三大典型根因与修复措施

1. **`NXDOMAIN`（域名确实不存在或命名空间跨区写错）**：
   - K8s 跨 Namespace 访问 Service 漏写了命名空间后缀（仅写了 `postgres` 而非 `postgres.infra.svc.cluster.local`）；
   - 外部云数据库/API 域名因环境变量注入包含尾部不可见换行符 `\r` 或空格导致拼出非法主机名。
2. **Kubernetes `ndots:5` 搜索域放大引发 `EAI_AGAIN` 超时**：
   - 默认 Pod `/etc/resolv.conf` 含 `options ndots:5`。访问外部域名如 `api.github.com`（仅 2 个点，小于 5）时，libc 会依次拼接 4 个集群 `search` 后缀做 A + AAAA 共 **8 次无效 UDP 查询**，最后才查真实 FQDN，高并发下极易打爆 CoreDNS。
   - **修复方案**：在 Deployment `dnsConfig` 中将 `ndots` 调低至 `2`（集群内部跨命名空间统一写完整域名），或额外部署 `NodeLocal DNSCache` 在本机拦截缓存 DNS 请求，同时在高频外部调用中复用 `httpx.AsyncClient` 连接池而非每次请求新建客户端重新解析 DNS。
3. **宿主机 `nf_conntrack` 连接跟踪表打满导致 UDP 53 丢包**：
   - 执行 `dmesg -T | grep -i conntrack`；若出现 `nf_conntrack: table full, dropping packet`，UDP DNS 报文会被内核直接丢弃表现为偶发 5 秒解析超时。需调大 `net.netfilter.nf_conntrack_max` 并排查短连接泄漏。
