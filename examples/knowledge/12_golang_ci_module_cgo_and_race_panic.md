# [CI-GO-01] Go CI 模块校验失败、CGO 交叉编译与 Data Race / Panic 排障手册

当 Go 服务在 CI 构建或线上运行出现 `go.sum` 校验报错、容器启动报 `no such file or directory` 或抛出 `panic: runtime error`、`WARNING: DATA RACE` 时，按构建环境一致性与 Goroutine 堆栈逐层排查。

## 一、Go Module 与容器化编译高频故障

1. **`verifying module: checksum mismatch` / `missing go.sum entry for module providing package`**：
   - 原因：开发者本地修改了 `go.mod` 或升级依赖后未提交 `go.sum`，或私有仓库未配置 `GOPRIVATE` / `GONOSUMDB` 导致向公网 `sum.golang.org` 校验失败。
   - **修复方案**：CI 显式执行 `go mod tidy && git diff --exit-code go.mod go.sum` 门禁；构建命令统一加 `-mod=readonly` 禁止 CI 隐式篡改依赖清单。
2. **Docker Alpine / Scratch 镜像启动即报 `exec ./app: no such file or directory`（文件明明存在）**：
   - **高频隐蔽根因**：构建阶段未关闭 `CGO_ENABLED`（默认开启时链接了 `glibc` 动态库 `/lib64/ld-linux-x86-64.so.2`），而运行阶段使用了 `alpine`（`musl libc`）或 `distroless/static`、`scratch` 基础镜像，内核找不到动态链接器时报出极具误导性的 `no such file or directory`。
   - **修复方案**：纯 Go 服务构建显式指定 `CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -trimpath -ldflags="-s -w"`；若依赖 SQLite / RocksDB 等 C 库必须开 CGO，则编译镜像与运行镜像必须保持完全相同的 libc 发行版（如统一 `debian:bookworm-slim`）。

## 二、运行时 Panic 与并发 Data Race 定位

1. **`fatal error: concurrent map read and map write` / `concurrent map writes`**：
   - Go 原生 `map` 并发不安全且该 `fatal error` **无法被 `recover()` 捕获**，会直接杀死整个进程！
   - **修复方案**：CI 测试必须默认开启竞态检测器 `go test -race ./...`，将共享字典保护在 `sync.RWMutex` 内或替换为读多写少的 `sync.Map`。
2. **`panic: runtime error: invalid memory address or nil pointer dereference`**：
   - 从 `goroutine N [running]:` 栈顶第一条业务源码文件 `pkg/foo/bar.go:142` 对照最近一次 `git diff` 排查：常见于 `err != nil` 漏判后直接解引用返回指针、或将具体类型的 `nil` 指针赋给 `interface` 导致 `iface != nil` 误判为真。
