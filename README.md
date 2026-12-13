<div align="center">

# 观微 Agent · Weiguan

**集主动巡检告警、长日志故障诊断 Agent 与中文运维知识库问答于一体的工程化 AI Agent 平台**

[![Python](https://img.shields.io/badge/Python-3.12+-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-Async%20API-009688?style=flat-square&logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![LangGraph](https://img.shields.io/badge/LangGraph-StateGraph-1C3C3C?style=flat-square)](https://github.com/langchain-ai/langgraph)
[![MCP](https://img.shields.io/badge/Protocol-MCP%20%2B%20HITL-6366F1?style=flat-square)](#personal-agent-扩展能力最小侵入模块)
[![RAG](https://img.shields.io/badge/RAG-ChromaDB%20%2B%20BGE%20ONNX%20%2B%20BM25-FF6F00?style=flat-square)](https://www.trychroma.com/)
[![Tests](https://img.shields.io/badge/pytest-271%20passed-16A34A?style=flat-square)](#测试与验证)

在单一 FastAPI 服务中落地 **长日志分层诊断 Agent**、**双路混合检索防幻觉 RAG**、**事务性 Outbox 监控告警** 与 **零依赖 MCP / HITL 记忆闭环**，<br/>
已通过 **271 项 pytest 自动化回归测试** 验证。

</div>

---

## 核心特性

- **分层日志诊断与上下文压缩**：长短日志自适应路由，超长日志先经**跨语言降噪 L2 逻辑回归**零依赖初筛（单核毫秒级剔除 **99%** 噪声，使多轮诊断输入 Token 中位数降低 **80%**），再由 `LangGraph StateGraph` 编排只读检索与行窗回查、Schema 校验自修复并隔离 Prompt 注入。
- **垂直中文 RAG 与分层防幻觉**：离线支持 Markdown / PDF / Word 解析、**Contextual Chunking** 与版本化索引热切换；在线融合 **ChromaDB + BGE** 与 **SQLite FTS5 BM25**（`0.6 / 0.4` 加权 RRF）并经 **BGE Reranker（ONNX 量化）0.5 置信度门控**精排（门控准确率 **94.6%**），生成层经独立核验与 **SSE 逐行引用强校验**，证据不足显式拒答。
- **主动巡检告警、HITL 记忆与 MCP Server**：基于 `asyncio` 独立巡检与 SQLite 部分唯一索引维护故障状态机，`BEGIN IMMEDIATE` 事务性 Outbox 原子落盘故障建单、自动入队诊断与**飞书 HMAC-SHA256 签名**卡片告警；内置经 **HITL 人工原子审批**才落库的确认式长期记忆，并封装零依赖 **MCP Server**（JSON-RPC 2.0 stdio）供外部 IDE Agent 安全挂载。
- **高可靠异步队列与生产级安全防线**：基于 `FastAPI + SQLite` 原子 `UPDATE ... RETURNING` 实现多线程队列、启动中断回收及脱敏前 SHA-256 `Idempotency-Key` 幂等防重（409 冲突拦截）；同步落地网关 HMAC 鉴权、滚动限流、日预算与 `model.pause` 熔断降级，以及**跨多行私钥/JSON 物理行号零偏移**全链路密钥脱敏与审计日志。

---

## 系统架构

```mermaid
flowchart LR
    U["Web UI / CLI / REST / MCP Client"] --> GW["FastAPI 网关<br/>HMAC鉴权 · 限流 · 幂等 · 脱敏"]

    subgraph A["链路一：长日志诊断 Agent"]
        GW -->|"POST /tasks"| Q["SQLite 异步队列<br/>原子 UPDATE...RETURNING"]
        Q --> W["Worker 线程池"]
        W --> R["跨语言 L2 逻辑回归初筛<br/>剔除 99% 噪声"]
        R --> LG["LangGraph StateGraph<br/>有界只读循环 + Schema 自修复"]
        LG <-->|"search_logs / read_log_window"| T["只读日志工具与 Runbooks"]
    end

    subgraph B["链路二：混合检索防幻觉 RAG"]
        DOC["MD / PDF / DOCX"] --> IDX["Contextual Chunking<br/>版本化索引热切换"]
        GW -->|"/knowledge"| HYB["双路召回<br/>ChromaDB BGE + SQLite FTS5 BM25"]
        HYB --> RRF["0.6/0.4 加权 RRF<br/>ONNX Reranker 0.5 门控"]
        RRF --> SSE["SSE 流式生成 + 逐行引用校验 / 拒答"]
    end

    subgraph C["链路三：主动监控 · HITL 记忆 · MCP"]
        MON["asyncio 独立巡检"] --> OUT["BEGIN IMMEDIATE 事务性 Outbox<br/>飞书签名告警 + 自动入队诊断"]
        GW -->|"/actions & /memories"| HITL["HITL 人工原子审批<br/>确认式长期记忆"]
        GW -->|"stdio JSON-RPC 2.0"| MCP["零依赖 MCP Server"]
    end
```

---

## 核心离线评测指标

| 评测维度 | 数据集 / 规模 | 关键结果 |
| :--- | :--- | :--- |
| **CI 日志跨仓库 5 折评测** | JetBrains CI 公开集（29 仓库 / 68 案例 / 11.1 万行） | Hit@1 由 TF-IDF 基线 `64.7%` 提至 **`89.7%`**，**MRR@5 达 `0.929`**，长日志多轮输入 Token 中位数降低 **`80%`** |
| **中文运维 RAG 消融评测** | 110 题运维评测集（含可答与拒答题） | 全量 **Hit@5 `87.5%`**、**MRR@5 `0.801`**（较纯向量检索提升 **`28.1%`**）；ONNX 量化重排 `0.5` 门控准确率 **`94.6%`** |
| **SSE 流式引用强校验回放** | 40 条对抗与合法回放样本 | 非法引用拦截率 **`100%`**，合法引用保留率 **`100%`** |
| **全栈工程回归测试** | `tests/` 自动化测试套件 | **`271 项 pytest`** 自动化回归测试全部通过 |

> 说明：完整评测脚本位于 `evals/` 目录，可通过 `evals.evaluate_ci`、`evals.evaluate_rag` 与 `evals.rag_grounding_replay` 在本地复现。

---

## 项目结构

```text
weiguan/
├── guanwei/
│   ├── main.py              # 本地 FastAPI 服务启动入口
│   ├── config.py            # 路径、模型、并发与预算参数
│   ├── interfaces/          # Web 页面、REST/SSE 接口与 CLI
│   ├── tasks/               # Worker 线程池与启动生命周期管理
│   ├── agent/               # LangGraph 编排器、提示词与流式引用校验
│   ├── memory/              # 单次调查状态定义
│   ├── tools/               # 只读日志检索工具与执行器
│   ├── retrieval/           # 混合检索（RRF/Rerank）、Runbooks 与 CI 排序器
│   ├── ingestion/           # MD / PDF / DOCX 解析切片与版本化建库
│   ├── models/              # OpenAI 客户端与本地 BGE 模型封装
│   └── storage/             # SQLite 任务存储与 ChromaDB 索引管理
├── evals/                   # CI 数据准备、训练与跨仓库评测脚本
├── examples/                # 示例知识库文档与 CI 日志样例
├── scripts/                 # 模型下载、索引检查与本地密钥配置
└── tests/                   # 自动化回归测试
```

---

## 快速开始（Windows PowerShell）

### 1. 启动日志诊断服务

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\Start-Agent.cmd
```

启动后浏览器自动打开 <http://127.0.0.1:8000/>：
- **本地预览（免费）**：选择内置 CI 示例并提交预览，即可查看排序器筛选出的候选证据与行号；也可在虚拟环境中执行 `python -m guanwei.interfaces.cli --dry-run`。
- **正式诊断（调用模型）**：配置环境变量 `OPENAI_API_KEY`（或运行 `python -m scripts.set_local_key` 本地隐藏输入），并通过 `OPENAI_MODEL` 指定模型。默认启动 10 个 Worker 线程，可通过 `AGENT_WORKER_COUNT` 或 `--task-workers` 调整。

## 启用运维监控

复制[飞书监控示例](examples/monitor.json)，将目标的 `url` 改为业务健康检查地址。以下命令在仓库根目录执行，输入的机器人 Webhook 仅供当前进程及其子进程使用。

```powershell
Copy-Item examples/monitor.json monitor.json
notepad monitor.json
$env:GUANWEI_FEISHU_WEBHOOK_URL = [System.Net.NetworkCredential]::new('', (Read-Host '飞书机器人 Webhook' -AsSecureString)).Password
.\Start-Agent.cmd --monitor-config monitor.json
```

启动器会打开监控页，默认地址为 <http://127.0.0.1:8000/monitor>。若其他程序占用 8000，会自动尝试 8010。也可以用 `--port` 指定端口。若要更换正在运行的观微配置，先退出原进程再启动。每个目标独立巡检，示例在每次探测结束后等待 30 秒再检查。连续失败 3 次建立一条故障，持续失败沿用同一条记录，随后连续成功 2 次发送恢复通知。2xx 表示端点响应正常，重定向及其他状态码算作失败。

| 需求 | 配置与结果 |
| --- | --- |
| 收集定位证据 | 在目标中添加 `"log_file": "logs/orders.log"`。相对路径以配置文件所在目录为准，使用监控主机能读取的 UTF-8 应用日志。失败时从末尾 16 KiB 最多摘取 3 条错误线索。时间和因果关系仍需结合业务确认。 |
| 接收飞书告警 | 示例选择飞书群自定义机器人，可用“观微”作关键词。群里只发目标、告警类型、时间、故障与通知编号、探测状态和可选详情链接。启用机器人签名校验时，通过环境变量 `GUANWEI_FEISHU_SIGNING_SECRET` 提供对应密钥。本机演练可选 `"notification_channel": "log"`。 |
| 从消息认领故障 | 将 `monitor_url` 填为值班人能访问的监控页，例如 `https://ops.example.org/monitor`。飞书卡片中的“查看故障”会打开对应记录。保留 `null` 时发送文字通知，仍可在观微网页认领。 |
| 提醒未认领的故障 | `reminder_after_seconds` 默认 300，从故障首条通知成功投递时起算。同一故障只创建一条提醒记录，等待发送的提醒会在认领或恢复时取消。设为 0 可关闭新提醒。 |
| 自动调用现有 Agent | 将 `live_diagnosis` 设为 `true`，并配置可用的模型和凭据。每次新故障入队一个诊断任务，模型可搜索本次采集的证据；在监控页打开任务查看结果。默认关闭，基础巡检和告警可独立运行。 |
| 长期值守 | 在常开主机上安装 [systemd 服务](examples/monitor-service.md)，支持开机启动和异常退出后重启。整个应用使用单个 Uvicorn 进程。 |

本机模式允许手填显示名。团队模式下，值班人登录后点“我来处理”，服务端以登录身份记录首位认领人和时间。认领后继续巡检，达到恢复阈值才关闭故障。

目标名称用于关联同一服务的历次故障。故障、诊断任务编号和待发通知均保存在项目的 SQLite 中，启动时自动升级旧监控表。发送失败会退避重试，恢复通知沿用故障触发时的渠道。关闭飞书渠道时，待发飞书通知会保留到重新启用。已交给飞书的请求可能在认领后到达；若对端已接收但确认中断，可能收到同一通知编号的重发。服务重启后巡检继续，受到中断的模型任务标为失败，可在任务详情核对。可参考[飞书自定义机器人指南](https://open.feishu.cn/document/client-docs/bot-v3/add-custom-bot?lang=zh-CN)。

## 权限和安全配置

默认使用本机模式，只接受回环连接和本地主机名，拒绝带代理转发头的请求。共享使用时，通过已有的企业单点登录网关提供 HTTPS 入口。部署步骤如下。

1. 复制 `examples/access.json` 为 `access.json`，把示例用户名换成网关认证后给出的稳定账号，服务名称与监控配置的 `targets[].name` 完全一致。`view` 可看该服务及其诊断，`claim` 可看并认领，`*` 表示所有服务。`knowledge: true` 可访问整个共享知识库。个人提交的任务及订阅流归提交人，旧版无主的手动任务仅在本机模式可读。
2. 在观微服务设置 `GUANWEI_ACCESS_CONFIG` 指向该文件，同时在服务和网关的受保护配置中设置同一份随机 `GUANWEI_PROXY_TOKEN`（至少 32 个可见 ASCII 字符）。只配置其中一项会阻止启动。修改名单或轮换密钥后重启服务。
3. 网关完成身份认证后，用认证系统给出的账号覆盖 `X-Forwarded-User`，用网关密钥覆盖 `X-Guanwei-Proxy-Token`。覆盖客户端提供的同名头，保留外部 Host 和可信的 HTTPS 协议信息，使浏览器同源校验通过。后端继续监听回环地址，仅由同机网关连接，密钥留在服务器端。值班人员通过网关打开监控页。参考 [NGINX 认证子请求](https://nginx.org/en/docs/http/ngx_http_auth_request_module.html)。

诊断工具只读当前任务已脱敏的日志。`search_logs` 按字面子串搜索，`read_log_window` 按物理行号读取上下文，半径默认 10 行、最大 20 行，每行最多显示 500 个字符。两种工具共用三次调用额度。监测目标和本地日志路径由管理员在监控配置中指定。手动任务、监控证据和知识问答的模型输入使用统一脱敏规则，识别常见的口令字段、Authorization、Cookie、Webhook 和私钥。历史任务在读取时过滤，既有数据库文件和备份不会被批量改写。业务自定义秘密格式需要增加规则与测试。

| 运行控制 | 默认行为 |
| --- | --- |
| 提交限流 | 每个身份滚动 60 秒内共可提交 30 次任务或知识请求；通过 `GUANWEI_SUBMITS_PER_MINUTE` 调整。 |
| 模型调用预算 | 每个身份每天 100 次，全局每天 1,000 次，按 UTC 零点重置。通过 `GUANWEI_MODEL_DAILY_CALLS` 和 `GUANWEI_MODEL_GLOBAL_DAILY_CALLS` 调整。自动诊断按监控目标计数，工具返回后再次请求模型也消耗次数。 |
| 暂停模型 | 在任务数据库同目录创建空文件 `model.pause`（默认 `.cache/model.pause`），即可暂停后续模型请求，删除后恢复。也可用 `GUANWEI_MODEL_DISABLED=1` 启动。正在执行的模型请求可继续完成，基础探测与告警继续工作。 |
| 查审计记录 | 在项目环境运行 `python -m guanwei.security.audit --last 20`，可查看任务、知识检索、模型与工具、故障查看与认领、通知送达等操作的时间、身份、动作和资源编号。记录保存在本地 SQLite。 |
| Linux 服务隔离 | 服务模板使用专用账户、禁止提权、只读项目目录和可写缓存。监测与诊断共享该服务的权限。详见[部署说明](examples/monitor-service.md)。 |

### 2. 启用混合检索文档问答

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[knowledge]"
.\.venv\Scripts\python.exe -m scripts.setup_knowledge
.\.venv\Scripts\python.exe -m guanwei.ingestion.build_index examples/knowledge
```

打开 <http://127.0.0.1:8000/knowledge>，可试问「数据库连接池耗尽时应该检查哪些指标？」：
- **仅检索**：返回双路召回融合及 BGE 精排后的来源片段与出处。
- **生成回答**：以 SSE 流式返回逐行带引用编号的结论；证据不足时显式拒答。

调用 `POST /tasks` 时可带 `Idempotency-Key`。同一用户以相同键和内容重试时返回原任务号，修改输入会返回 HTTP 409。

### 公开错误日志

在仓库根目录运行以下命令导入公开日志数据与本地验证：

```powershell
.\.venv\Scripts\python.exe -m guanwei.ingestion.public_logs
.\.venv\Scripts\python.exe -m evals.evaluate_ci --source .cache/public_logs/logchunks-python.json
.\.venv\Scripts\python.exe -m guanwei.interfaces.cli --dry-run --log-file .cache/public_logs/loghub/Zookeeper_2k.log --start-line 545 --end-line 553
```

---

## 测试与验证

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[test,graph,knowledge,train]"
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m evals.evaluate_ci
.\.venv\Scripts\python.exe -m evals.compare_ci --case 108
npm ci
npm run lint
```

### 运维知识库离线评测

```powershell
.\.venv\Scripts\python.exe -m evals.prepare_rag_corpus
.\.venv\Scripts\python.exe -m evals.build_rag_index
.\.venv\Scripts\python.exe -m evals.rag_gold
.\.venv\Scripts\python.exe -m evals.evaluate_rag --workers 3
```

---

## Personal Agent 扩展能力（最小侵入模块）

- **标准 MCP Server（`guanwei/interfaces/mcp_server.py`）**：基于零额外依赖的 JSON-RPC 2.0 stdio 实现 Model Context Protocol，直接暴露 `search_knowledge`、`preview_ci_log`、`get_monitor_status`、`submit_diagnosis` 四个工具，支持 Cursor、Claude Desktop 等外部个人智能体直接挂载；所有输出均经过脱敏并写入审计日志。运行方式：`python -m guanwei.interfaces.mcp_server`。
- **跨任务长期记忆（`guanwei/memory/long_term.py`）**：在独立 SQLite 表 `agent_memories` 中仅沉淀**经人工确认的根因或显式运维偏好**（防止未核实幻觉自我污染记忆库）。通过 `GET/POST /memories` 管理，并在后台 Worker 诊断同服务或同操作人任务时按需召回 Top 3 脱敏历史参考。
- **Human-in-the-loop（HITL）审批闭环（`guanwei/agent/actions.py`、`guanwei/interfaces/actions_api.py`）**：对白名单建议动作（`rerun_probe`、`save_confirmed_memory`、`create_ticket_draft`）采用 `pending → approved → executed/failed` 严格单向状态机，通过 `POST /actions` 提案、`POST /actions/{id}/approve` 与 `/reject` 审批；批准阶段在 SQLite `BEGIN IMMEDIATE` 事务中原子抢占状态，杜绝并发重复执行并全程落审计。

> 运行时产生的任务数据库、版本化索引与下载模型保存在 `.cache/`，本地凭证保存在 `.secrets/`（均已纳入 `.gitignore`）。
