<div align="center">

<p>
  <strong>简体中文</strong> | <a href="README.en.md">English</a> | <a href="README.ja.md">日本語</a>
</p>

<h1>🔍 观微 Agent · Weiguan</h1>

<p>
  <strong>面向研发 CI 构建失败与后端服务异常的多智能体自动排障与运维知识库系统</strong>
</p>

<p>
  先替你从上万行脏日志里滤掉 <strong>99%</strong> 刷屏噪声并保住精确行号，<br/>
  再并行联动 <strong>日志上下文 · 本地 Git 近期代码改动 · 运维排障手册</strong> 交叉定位根因，<br/>
  证据不足直接拒答，高危提单必须人工点确认才放行。
</p>

<p>
  <img src="https://img.shields.io/badge/Python-3.12+-254979?style=flat-square&logo=python&logoColor=white" alt="Python 3.12+" />
  <img src="https://img.shields.io/badge/FastAPI-Async%20Gateway-009688?style=flat-square&logo=fastapi&logoColor=white" alt="FastAPI" />
  <img src="https://img.shields.io/badge/LangGraph-Parallel%20Multi--Agent-1A365D?style=flat-square" alt="LangGraph" />
  <img src="https://img.shields.io/badge/PostgreSQL%20·%20Redis%20·%20Milvus-Production%20Stack-4A6FA5?style=flat-square" alt="PostgreSQL Redis Milvus" />
  <img src="https://img.shields.io/badge/MCP%20%2B%20HITL-Safe%20Automation-6366F1?style=flat-square" alt="MCP + HITL" />
  <img src="https://img.shields.io/badge/pytest-348%20passed-16A34A?style=flat-square" alt="348 passed" />
  <a href="LICENSE">
    <img src="https://img.shields.io/badge/License-MIT-blue?style=flat-square" alt="MIT License" />
  </a>
</p>

<br/>

<img src="docs/images/guanwei_01_five_layer_overview.png" alt="观微 Agent 五层系统架构与三大应用场景" width="920" />

</div>

---

## 为什么做观微？

> **别把几万行原始日志直接扔给大模型——既贵、又慢、还爱瞎编命令。**

在真实研发和值班场景里，构建挂了或服务报 `502` 时，真正花时间的往往不是改那两行代码，而是人工在三处地方来回翻找：

1. **日志太脏太长**：一次构建或服务异常动辄上万行，夹着彩色控制码、下载进度条、心跳健康检查，真正致命的报错藏在角落里。
2. **光看日志不知道谁改坏了代码**：日志只报了文件名和行号，还要切去代码仓翻 `git blame` 和最近的 `git diff` 才能定位可疑提交。
3. **直接问大模型容易瞎编危险指令**：没有团队排障手册约束、也没有引用核验与人工审批，模型很容易胡编参数甚至误操作外部系统。

**观微把这件事做成了三个开箱即用的真实入口**：
- **CI 构建失败自动诊断**：接入 `GitHub Webhook`（`HMAC` 验签），流水线一红就自动拉日志、查近期代码改动、生成排障结论和工单草稿。
- **后端服务主动健康巡检**：后台 `asyncio` 探针定时检查核心服务，连续失败时自动建故障单、推送飞书签名告警卡片并自动入队诊断。
- **排障工作台与 IDE MCP 挂载**：支持浏览器实时看 `SSE` 流式排障进展，也提供 `JSON-RPC 2.0 stdio` 规范的 `MCP` 服务，可在 `Cursor` / `Claude Desktop` 里直接调用。

---

## 数据进门怎么洗、怎么排队？

<p align="center">
  <img src="docs/images/guanwei_02_cleaning_and_queue.png" alt="故障数据进门：五步清洗降噪与 PostgreSQL 事务外异步队列" width="920" />
</p>

一条上万行的脏日志打进观微后，不会直接喂给模型，而是先过五道关：

1. **Redis 网关防洪**：`Lua` 原子脚本实现滑动窗口限流和 `Idempotency-Key` 幂等防重（同键同内容返原任务，同键改内容拦 `409`）；`SET NX EX` 对突发重复告警做防抖合并。
2. **保行号的多行密钥脱敏**：清理跨多行私钥块、`Bearer Token`、数据库密码与 `Cookie` 时，**原样保留每一个 `\n` 换行符**，确保脱敏前后物理行号 `L1 ~ L10000` `100%` 对齐，后续工具按行号回查不会读偏。
3. **PostgreSQL 本地消息表与事务外队列**：故障建单（部分唯一索引防重）、诊断任务与待发飞书告警在**同一个短事务**里写入防漏报；后台 `Worker` 用 `FOR UPDATE SKIP LOCKED` 抢到任务后**立刻提交释放数据库连接**，把耗时十几秒的大模型调用移到事务外面执行，避免占满连接池。
4. **Drain 前缀树模板去重**：剥离 `ANSI` 颜色码与进度条，掩码时间、`IP`、`UUID`，把成千上万行重复刷屏折叠成模板，过滤约 `99%` 无关行。
5. **多语言堆栈提取与尾部因果重排**：覆盖 `Python`、`Java`、`Go`、`Rust`、`C++/CMake`、`TS/Node` 及通用编译器与 `TAP` 测试协议；同一模板同时保留首次和靠近退出点的末次致命报错，按严重度、用户业务源码权重与距退出点距离重排，省下 `80%+` 输入 `Token`。

---

## 多 Agent 怎么并行？出错怎么自修复？最后怎么收尾？

<p align="center">
  <img src="docs/images/guanwei_03_react_loop_and_closing.png" alt="LangGraph 三路并行、ReAct 报错自修复循环与安全收尾闭环" width="920" />
</p>

清洗完的精简证据包写完第一个断点后，由 `LangGraph Send` 同时并行派出 **3 个专职子 Agent**：

- **日志分析子 Agent（4 轮有界 ReAct + 参数报错自修复）**：按需调用只读工具 `search_logs` / `read_log_window` 翻查原始日志行窗。如果模型传错 `JSON` 参数，校验层当场拦下并把错误码拼成纠错提示塞回上下文，下一轮锁死 `tool_choice="required"` 逼模型改好参数**再来一次 ReAct**；连续错 2 次或满 4 轮直接安全熔断，绝不死循环。
- **Git 代码比对子 Agent**：拿到初筛抽出的报错文件与行号后，强制用 `shell=False` 加 `--` 隔离参数防止命令注入，在本地仓库只读运行 `git blame` 与近期 `git diff` 定位可疑提交。
- **知识库检索子 Agent（三路分流 + 两阶段重排校准）**：实时故障与任务状态查 `PostgreSQL`，最新源码直接读本地 `Git` 且**硬拦截纯源码写入向量库**防止代码过期，只有排障手册与事故复盘进入 `Milvus + BM25` 做 `0.2 / 0.8` 混合召回。经本地 `BGE ONNX Reranker` 卡 `>= 0.5` 门控拦截超纲问题，并在高分饱和区引入一阶段 `RRF` 排位先验打破相邻切片平局；首轮无命中自动改写查询重检 1 次。

**最后过 4 道安全收尾关卡**：
1. **主控汇总与断点续跑**：交叉对齐日志行号 `L<n>`、`Git` 提交与排障手册；每完成一个节点都在短事务写 `task_checkpoints`，服务重启直接从断点接着跑，前端 `SSE` 断网可凭 `Last-Event-ID` 补发历史进度。
2. **SSE 输出前逐句原文引用核验**：先在后台收齐草稿，硬校验每一句末尾带合法编号且引文在来源原文里一字不差连续出现（`<= 120` 字），整段过关才推给前端，否则显式拒答。
3. **人工确认原子审批提单（HITL）**：模型无权直接写外部系统，只能生成 `pending` 工单草稿；经人工点击确认并在数据库原子抢占状态后，才真正调 `GitHub Issues API` 提单或触发探针复查恢复。
4. **确认式长期经验库**：仅将人工审批确认过的脱敏根因按报错签名存入长期记忆，彻底切断模型幻觉自我污染。

---

## 三层质量门真实评测成绩

> 所有数据均来自仓库内可本地一键复现的公开数据集或确定性回放脚本，**明确区分公开真实数据与构造回归集**，不混报、不夸大。

| 评测层级与数据集 | 关键准确度与召回指标 | 实测结果 |
| :--- | :--- | :--- |
| **日志定位 · `LogChunks` 真实 Python 构建集（30 例）** | 首块定位准确率 `Block Hit@1` / 案例命中率 / 噪声过滤 | **`96.67%`** / **`100.00%`** / 过滤 **`98.94%`**（省 `98.61%` Token） |
| **日志定位 · `LogChunks` 跨 77 仓多语言集（151 例抽样）** | `Block Hit@1` / `Hit@5` / 案例命中率 / `MRR@5` | **`65.56%`** / **`82.12%`** / **`83.44%`** / `0.721`（过滤 `98.55%`） |
| **知识检索 · 70 篇开源运维文档（110 题冻结评测）** | 首条准确率 `Hit@1` / `Hit@5` / `MRR@5` / 超纲门控准确率 | **`82.50%`**（术语 `85.0%` · 语义 `80.0%`） / **`91.25%`** / **`0.8635`** / **`96.36%`**（误拒仅 `1.25%`） |
| **轨迹与路由 · 30 条三路查询 + 工具异常注入** | 三路分流准确率 / 源码入库拦截 / 参数报错单轮自修复率 | **`100.00%`** / **`100.00%`** / **`100.00%`** |
| **防幻觉与回归 · 40 条 SSE 对抗回放 + 16 例回归轨迹** | 伪造引用拦截率 / 脱敏行号一致率 / 回归根因准确率 / 单测 | **`100.00%`**（22/22） / **`100.00%`** / **`97.92%`** / **`348 passed`** |

---

## 快速启动

### 方式一：Docker Compose 一键启动完整五层栈

复制 `.env.example` 为 `.env` 并填入模型密钥（以及可选的 GitHub / 飞书配置），拉起 `PostgreSQL 16`、`Redis 7`、`Milvus 2.5` 与观微服务：

```bash
cp .env.example .env
docker compose up -d
```

启动后访问 `http://127.0.0.1:8000` 打开排障工作台，访问 `http://127.0.0.1:8000/monitor` 查看巡检与故障面板。

### 方式二：本地 Python 零容器离线验证

本地未启动外部容器时，系统自动平滑回退到 `SQLite WAL` 与内存限流器，可直接跑通全量测试与评测：

```bash
python -m venv .venv
# Linux / macOS: source .venv/bin/activate
# Windows PowerShell: .\.venv\Scripts\Activate.ps1
pip install -e ".[test,graph,knowledge]"
python -m guanwei.ingestion.build_index examples/knowledge
python -m pytest -q
python -m evals.agent_accuracy_benchmark
```

---

<details>
<summary><strong>📂 查看项目目录树</strong></summary>

```text
weiguan/
├── docker-compose.yml              # PostgreSQL + Redis + Milvus + Guanwei 编排
├── pyproject.toml                  # 依赖与打包配置
├── .env.example                    # 脱敏环境变量模板
├── docs/images/                    # 高清五层架构、清洗队列与 ReAct 循环大图
├── guanwei/
│   ├── main.py                     # 服务启动入口
│   ├── config.py                   # 环境配置与运行参数
│   ├── interfaces/                 # FastAPI 网关、SSE 断线重连、GitHub Webhook、MCP 服务
│   ├── security/                   # Redis Lua 限流防抖幂等、鉴权、保行号多行脱敏与审计
│   ├── agent/                      # LangGraph 并行编排、子 Agent、ReAct 自修复、HITL 审批与引用核验
│   ├── retrieval/                  # 三路数据源分流、Drain 日志去重与尾部重排、BM25+Milvus 混合检索
│   ├── tools/                      # 只读日志搜索/行窗读取与 shell=False 安全 Git 工具
│   ├── storage/                    # PostgreSQL 生产存储、SQLite WAL 本地回退与 Milvus 向量库
│   ├── tasks/                      # 事务外大模型执行 Worker、步骤断点保存与重启恢复
│   ├── monitoring/                 # 定时健康探针、多行堆栈采集、故障状态机与飞书签名告警
│   ├── memory/                     # 多智能体运行态与确认式长期经验库
│   └── ingestion/                  # Markdown / PDF / Word 解析切片与版本化索引热切换
├── examples/
│   ├── monitor.json                # 主动巡检配置示例
│   └── knowledge/                  # 16 篇生产运维与多语言构建排障手册
├── evals/                          # 三层准确度评测套件、轨迹回放、RAG 消融与数仓管线
└── tests/                          # 348 项 pytest 单元测试与端到端集成测试
```

</details>

<details>
<summary><strong>🔌 查看核心 HTTP 接口、MCP 与评测命令</strong></summary>

- `POST /tasks`：提交构建或服务日志排障任务，支持 `Idempotency-Key` 幂等防重。
- `GET /tasks/{task_id}/events`：订阅步骤进度与最终诊断结论，支持 `Last-Event-ID` 断线补发。
- `POST /webhooks/github`：接收 GitHub Actions 失败回调，完成 `X-Hub-Signature-256` 验签与防抖后自动入队。
- `GET /actions` / `POST /actions/{action_id}/approve`：查看工单草稿，人工审批后调 `GitHub Issues API` 提单并写经验库。
- `python -m guanwei.interfaces.mcp_server`：以标准 `JSON-RPC 2.0 stdio` 模式启动 `MCP` 服务。
- `python -m evals.agent_accuracy_benchmark --live-rag`：一键复现三层质量门全量准确度报告。
- `python -m evals.trajectory_replay`：运行多语言与运维故障轨迹回放回归测试。

</details>

---

## License

本项目采用 [MIT License](LICENSE) 开源。
