# [CI-PY-01] Python CI 构建依赖冲突、C 扩展编译与 Pytest 失败排障手册

当 Python CI 流水线在安装依赖或执行 `pytest` 阶段报错中断时，优先提取底部首个真实 `Traceback` / `ERROR:` 锚点行，按**依赖锁文件与 Python ABI 不匹配**、**C/Rust 原生扩展缺失系统头文件**与**测试状态污染/异步循环泄漏**三类场景精准修复。

## 一、依赖解析与 Wheel 构建常见报错

1. **`ResolutionImpossible` / `ImportError: cannot import name 'X' from 'Y'`**：
   - 原因：`pyproject.toml` 或 `requirements.txt` 未锁定主版本上界（例如 `pydantic`、`langchain-core`、`pymilvus` 跨大版本升级破坏内部符号），导致 CI 拉取了当天刚发布的最新版包。
   - **修复方案**：生产服务与 CI 统一提交锁文件（`uv.lock` / `poetry.lock` / `pip-compile` 带哈希锁），并在 `pyproject.toml` 明确约束主次版本区间（如 `langgraph>=1,<2`、`psycopg[binary]>=3.2,<4`）。
2. **`Failed building wheel for ...` / `error: Microsoft Visual C++ 14.0 or greater is required` / `gcc: fatal error: Python.h: No such file`**：
   - 原因：CI 选用的 Python 版本（如刚升级的 Python 3.13/3.14）尚未发布对应预编译 `manylinux / win_amd64` 二进制 `.whl`，触发了本地源码回退编译，但精简镜像（`python:3.12-slim`）未安装 `build-essential`、`python3-dev`、`libpq-dev` 或 Rust `cargo`。
   - **修复方案**：优先改用自带二进制分发的包变体（例如用 `psycopg[binary]` 替代源码编译 `psycopg[c]`）并开启 `pip install --only-binary=:all:` 提前暴露缺 Wheel 包；确需编译则在多阶段 Dockerfile 的 `builder` 阶段安装编译工具链，运行阶段只拷贝虚拟环境。

## 二、Pytest 偶发失败（Flaky Test）与环境隔离问题

1. **单跑通过、全量 `pytest` 失败（模块级全局状态或环境变量泄漏）**：
   - 原因：前一个测试直接修改了 `os.environ["DATABASE_URL"]`、`@lru_cache` 缓存单例或全局内存中限流计数器而未清理。
   - **修复方案**：一律使用 `pytest` 的 `monkeypatch.setenv` / `monkeypatch.setattr` 自动回滚，对带 `@lru_cache` 的工厂函数在 fixture `teardown` 中调用 `.cache_clear()`，数据库与索引目录强制使用 `tmp_path` 隔离。
2. **Windows 与 Linux 路径分隔符 / 文件句柄占用（`PermissionError: [WinError 32]`）**：
   - Windows 下 SQLite 连接或 `NamedTemporaryFile` 未显式 `close()` 前无法被删除或原子 `replace()`；必须使用 `with closing(sqlite3.connect(...)) as db:` 确保句柄在离开作用域时立即释放。
