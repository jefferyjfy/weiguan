# 观微 Agent — 多智能体故障排障与运维知识库系统

面向研发 CI 构建失败与后端服务异常排障场景，提供从长日志降噪定位、本地代码变更关联排查、运维知识库混合检索到人工审批提单的完整工程实现。

**核心技术栈**：`Python 3.12` · `FastAPI` · `LangGraph` · `PostgreSQL` · `Redis` · `Milvus` · `Git` · `BGE ONNX` · `MCP` · `Docker Compose`

---

## 一、五层系统架构

系统按职责清晰划分为前端交互与离线评测、应用网关、多智能体协作、知识检索与工具、数据存储与异步队列五层：

```mermaid
flowchart TB
    subgraph L1["第一层：前端交互与离线评测层"]
        WEB["Web 诊断台 / 监控面板 / SSE 事件流"]
        CLI["命令行工具 / JSON-RPC MCP 服务"]
        EVAL["离线评测数仓 / 故障测试集与执行轨迹回放"]
    end

    subgraph L2["第二层：应用网关与安全容错层"]
        GW["FastAPI 异步网关 / 身份与权限校验"]
        WH["GitHub Webhook 构建失败 HMAC 验签"]
        RG["Redis 滑动窗口限流 / 重复告警防抖 / Idempotency-Key 幂等防重"]
        RED["保留原始换行数的多行密钥脱敏"]
    end

    subgraph L3["第三层：多智能体协同编排层"]
        DEN["多语言日志模板去重与异常堆栈提取"]
        LA["日志分析子 Agent"]
        GA["Git 代码变更比对子 Agent"]
        KA["知识库检索子 Agent"]
        SUP["LangGraph 主控汇总节点"]
        HITL["高危动作工单草稿与人工确认审批"]
    end

    subgraph L4["第四层：知识检索与外部工具层"]
        SR["三路数据源分流路由器 + 源码入库拦截"]
        HYB["BM25 + BGE 向量 RRF 混合召回 / ONNX Reranker 阈值过滤"]
        GRD["SSE 输出前逐句原文引用核对"]
        EXT["本地只读日志与 Git 工具 / GitHub Issues API / 飞书卡片通知"]
    end

    subgraph L5["第五层：数据存储与异步队列层"]
        PG["PostgreSQL 业务库 / 本地消息表 / SKIP LOCKED 行锁队列 / 步骤检查点"]
        RD["Redis 限流状态与常见报错缓存"]
        MV["Milvus 向量库 + 本地全文索引"]
        MEM["按报错特征检索的历史确认经验库"]
    end

    WEB & CLI --> GW
    WH --> GW
    GW --> RG --> RED
    RED --> PG
    PG -->|"事务外执行大模型调用"| DEN
    DEN --> LA & GA & KA
    LA & GA & KA --> SUP
    KA --> SR --> HYB --> GRD
    LA & GA --> EXT
    SUP --> HITL --> EXT
    HITL --> MEM
    HYB <--> MV
    RG <--> RD
    EVAL -.->|"量化评估检索召回 / 工具调用 / 排障根因准确率"| L3 & L4
```

### 各层核心工程设计

1. **第一层：前端交互与离线评测层**
   - 提供浏览器诊断页面、实时巡检监控台、`CLI` 本地诊断入口，以及符合 `JSON-RPC 2.0 stdio` 规范的 `MCP` 服务，方便 `Cursor` 或 `Claude Desktop` 直接调用排障、任务状态查询与工单确认能力。
   - 内置离线评测数仓与执行轨迹回放管线，自动统计检索召回率、工具调用准确率与排障根因准确率。
2. **第二层：应用网关与安全容错层**
   - 利用 `Redis` 原子 `Lua` 脚本实现毫秒级滑动窗口限流与 `Idempotency-Key` 接口幂等锁，利用 `SET NX EX` 对突发重复构建失败与巡检告警做防抖抑制，并缓存高频常见报错结果。
   - 提供 `POST /webhooks/github` 接口校验 `X-Hub-Signature-256` 签名并将失败流水线自动入队。
   - 全链路采用保留原始换行数的多行密钥脱敏算法，清理私钥块、`Bearer Token`、数据库连接串与 `Cookie` 时不改变日志物理行号，保证后续行号引用前后一致。
3. **第三层：多智能体协同编排层**
   - 针对上万行多语言构建与服务日志刷屏严重的问题，先做日志模板聚类去重与多语言异常堆栈提取，过滤约 `99%` 无关刷屏输出，将模型输入 `Token` 减少约 `80%`，并抽出候选报错文件路径与异常符号。
   - 基于 `LangGraph StateGraph` 并行调度日志分析、`Git` 代码变更比对与知识库检索三个子 `Agent` 分头排查，最后由主控节点汇总输出根因定位、精确行号引用与修复建议。
   - 高风险外部操作先生成待确认草稿，经人工审批通过后才真正执行，避免模型误操作外部系统。
4. **第四层：知识检索与外部工具层**
   - 针对业务代码频繁提交导致向量库过期污染的问题，通过三路数据源分流路由器按数据类型分开检索：实时服务与故障状态查 `PostgreSQL`，最新源码与最近提交 `Diff` 读本地 `Git` 并禁止纯源码文件写入向量库，固定排障手册与事故复盘文档走 `Milvus`。
   - 结合 `BM25` 与 `BGE` 向量做 `RRF` 混合召回，经本地 `BGE ONNX Reranker` 重排和 `0.5` 分数阈值过滤拦截超纲问题，并在 `SSE` 流式下发前逐句核对原文引用，杜绝胡编运维命令。
   - 工单草稿经人工确认后，通过 `httpx` 调用 `GitHub Issues API` 创建带脱敏报错行号证据的 `Issue`，支持触发探针复查自动推进故障单恢复，并同步写入长期经验库。
5. **第五层：数据存储与异步队列层**
   - 在 `PostgreSQL` 中利用部分唯一索引防止同一服务重复建活跃故障单，并通过本地消息表在同一数据库事务内写入故障记录、诊断任务与待发飞书告警。
   - 基于 `SELECT ... FOR UPDATE SKIP LOCKED` 实现多 `Worker` 行锁异步队列；严格将耗时的模型推理移出数据库事务外执行，避免长调用占满数据库连接池。
   - 每完成一个编排步骤即在短事务内写入 `task_checkpoints` 与 `task_events`，支持服务重启后从上次完成步骤断点恢复，并通过 `GET /tasks/{task_id}/events` 支持 `Last-Event-ID` 历史事件补发与 `SSE` 断线重连。当本地离线开发或跑单测未启动外部容器时，自动回退至开启 `WAL` 模式的 `SQLite` 与内存限流器。

---

## 二、离线评测与验证结果

| 评测模块 | 测试集规模 | 实测结果 |
| :--- | :--- | :--- |
| 多语言 CI 日志降噪与证据提取 | JetBrains CI 公开集 29 个仓库 / 68 个故障案例 / 11.1 万行 | 过滤约 `99%` 无关日志，输入 `Token` 减少约 `80%`，`Hit@1` 达 `89.7%`，`MRR@5` 达 `0.929` |
| 运维知识库混合检索与拒答门控 | 110 道运维问答评测集，含精确术语、语义改写与超纲拒答题 | 混合召回 `Hit@5` 达 `87.5%`，`ONNX Reranker` `0.5` 阈值超纲拒答准确率达 `94.6%` |
| SSE 流式原文引用核验 | 40 条合法与伪造引用对抗样本 | 伪造引用拦截率 `100%`，合法引用保留率 `100%` |
| 真实故障测试集与执行轨迹回放 | `evals/trajectory_replay.py` 多语言构建与后端运维故障集 | 量化评估检索召回率、工具调用准确率、排障根因准确率与多行脱敏行号一致性 |

---

## 三、目录结构

```text
weiguan/
├── docker-compose.yml              # PostgreSQL + Redis + Milvus + Guanwei 容器编排
├── pyproject.toml                  # 项目依赖与打包配置
├── .env.example                    # 环境变量配置模板
├── guanwei/
│   ├── main.py                     # 本地服务启动入口
│   ├── config.py                   # 环境配置与运行参数
│   ├── interfaces/                 # FastAPI 路由、SSE 断线重连、GitHub Webhook、MCP 服务与前端页面
│   ├── security/                   # Redis Lua 限流防抖幂等、权限网关、多行保行号脱敏与审计
│   ├── agent/                      # LangGraph 多智能体编排、子 Agent、人工审批执行与引用核对
│   ├── retrieval/                  # 三路数据源路由、多语言日志去重堆栈提取、BM25+Milvus 混合检索
│   ├── tools/                      # 本地只读日志检索、行窗读取与 Git 代码变更比对工具
│   ├── storage/                    # PostgreSQL 生产存储引擎、SQLite WAL 本地引擎与 Milvus 向量存储
│   ├── tasks/                      # 事务外大模型执行 Worker、步骤断点保存与重启恢复生命周期
│   ├── monitoring/                 # 周期性健康探针、时间窗多行堆栈采集、故障状态机与飞书告警分发
│   ├── memory/                     # 多智能体运行态与按报错特征检索的历史经验库
│   └── ingestion/                  # Markdown / PDF / Word 文档解析切片与版本化索引构建
├── examples/
│   ├── monitor.json                # 外部服务巡检配置模板
│   └── knowledge/                  # 生产运维与多语言构建排障手册语料库
├── evals/                          # 五步离线评测数仓、轨迹回放管线、CI 与 RAG 评测脚本
└── tests/                          # 全链路 pytest 自动化单元测试与集成测试
```

---

## 四、快速启动

### 方式一：使用 Docker Compose 启动完整五层环境

复制 `.env.example` 为 `.env` 并填入模型密钥与可选的 GitHub / 飞书配置，一键拉起 `PostgreSQL 16`、`Redis 7`、`Milvus 2.5` 与观微服务：

```bash
cp .env.example .env
docker compose up -d
```

服务就绪后访问 `http://127.0.0.1:8000` 打开排障工作台，访问 `http://127.0.0.1:8000/monitor` 查看巡检与故障面板。

### 方式二：本地 Python 虚拟环境开发与离线验证

本地未启动外部 `PostgreSQL`、`Redis` 或 `Milvus` 容器时，系统自动切换至本地 `SQLite WAL` 与内存后备引擎，可直接运行完整单测与预览流程：

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m guanwei.ingestion.build_index examples/knowledge
.\Start-Agent.cmd
```

---

## 五、关键接口与评测命令

### 1. 核心 HTTP 与 MCP 接口

- `POST /tasks`：提交构建或服务日志排障任务，支持 `Idempotency-Key` 请求头幂等防重。
- `GET /tasks/{task_id}/events`：订阅任务执行步骤与最终诊断结果，支持 `Last-Event-ID` 断线重连补发历史步骤事件。
- `POST /webhooks/github`：接收 GitHub Actions 构建失败事件，完成 `X-Hub-Signature-256` 验签与 `Redis` 防抖后自动入队排障。
- `GET /actions` 与 `POST /actions/{action_id}/approve`：查看高置信诊断生成的工单草稿，人工确认后真实调用 `GitHub Issues API` 提单或触发探针复查，并将根因沉淀至长期经验库。
- `python -m guanwei.interfaces.mcp_server`：以标准 `JSON-RPC 2.0 stdio` 模式运行 `MCP` 服务，对外提供知识检索、日志预览、监控查询、任务提交、进度查询与工单审批工具。

### 2. 运行测试套件与离线评测管线

```powershell
# 运行全量 pytest 单元测试与集成测试
.\.venv\Scripts\python.exe -m pytest -q

# 运行真实故障测试集与执行轨迹回放评测
.\.venv\Scripts\python.exe -m evals.trajectory_replay

# 构建五步离线评测数仓并检查漏斗报告
.\.venv\Scripts\python.exe -m evals.data_warehouse

# 运行 CI 日志排序评测与 RAG 引用核验回放
.\.venv\Scripts\python.exe -m evals.evaluate_ci
.\.venv\Scripts\python.exe -m evals.rag_grounding_replay
```
