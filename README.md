<div align="center">

# 观微 Agent · Weiguan

**面向日志故障诊断与知识库文档问答的轻量级 AI Agent 平台**

[![Python](https://img.shields.io/badge/Python-3.12+-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-Async%20API-009688?style=flat-square&logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![LangGraph](https://img.shields.io/badge/LangGraph-StateGraph-1C3C3C?style=flat-square)](https://github.com/langchain-ai/langgraph)
[![ChromaDB](https://img.shields.io/badge/RAG-ChromaDB%20%2B%20BGE%20%2B%20BM25-FF6F00?style=flat-square)](https://www.trychroma.com/)
[![SQLite](https://img.shields.io/badge/Storage-SQLite%20%2B%20FTS5-003B57?style=flat-square&logo=sqlite&logoColor=white)](https://www.sqlite.org/)

在一个统一 FastAPI 服务中落地 **有界只读日志诊断 Agent** 与 **双路混合检索 RAG 问答**，<br/>
兼顾长日志上下文压缩、工具调用安全边界与流式引用可追溯。

</div>

---

## 核心特性

- **CI 日志证据排序器（零外部依赖推理）**：基于 JetBrains 公开 CI 数据集（29 仓库 / 68 案例 / 11.1 万行日志）按仓库所有者严格划分训练与跨仓库测试集，提取 22 维特征并按案归一化样本权重训练 L2 逻辑回归排序器；超过 6,000 字符的长日志先本地初筛候选证据，再由模型按需核查原日志。
- **LangGraph 有界工具循环与安全约束**：使用 `LangGraph StateGraph` 显式编排 `model ↔ search_logs` 调查循环（无 LangGraph 时优雅降级为纯 Python 循环），限制最大轮次、首轮强制检索与末轮强制收敛，并在系统提示中隔离日志不可信指令防范 Prompt 注入。
- **双路混合检索 RAG + 流式逐行引用校验**：离线支持 Markdown、Word（`.docx`）与文字版 PDF 解析切片及版本化索引热切换；在线融合 **ChromaDB + BGE 稠密向量** 与 **SQLite FTS5 BM25 稀疏检索**（`0.6 / 0.4` 加权 RRF + BGE Reranker 阈值精排），生成层通过 **SSE** 流式输出并逐行校验 `[1..N]` 引用合法性，无充分证据时显式拒答。
- **异步任务队列与状态治理**：`POST /tasks` 异步提交持久化至本地 SQLite，多线程 Worker 通过原子 `UPDATE ... RETURNING` 抢占任务防重复消费，服务启动阶段自动回收异常中断的残留任务。

---

## 系统架构

```mermaid
flowchart LR
    U["Web UI / CLI / API"] --> API["FastAPI 服务"]

    subgraph A["链路一：日志诊断 Agent"]
        API -->|"POST /tasks"| Q["SQLite 异步任务队列<br/>原子 UPDATE...RETURNING"]
        Q --> W["Worker 线程池"]
        W --> R["22 维逻辑回归证据排序器<br/>长日志初筛"]
        R --> LG["LangGraph StateGraph<br/>有界只读循环"]
        LG <-->|"search_logs / Runbooks"| T["只读日志检索工具"]
    end

    subgraph B["链路二：混合检索文档问答 RAG"]
        DOC["MD / PDF / DOCX"] --> IDX["切片与版本化建库"]
        API -->|"/knowledge"| HYB["双路召回<br/>ChromaDB BGE + SQLite FTS5 BM25"]
        HYB --> RRF["0.6/0.4 加权 RRF + BGE Reranker"]
        RRF --> SSE["SSE 流式生成 + 逐行引用校验 / 拒答"]
    end
```

---

## 跨仓库 CI 证据排序评测

在 [JetBrains CI Builds Repair](https://huggingface.co/datasets/JetBrains-Research/lca-ci-builds-repair) 公开数据集上按仓库所有者严格划分（21 仓库 51 案训练 / 8 仓库 17 案跨仓库保留测试），各策略仅评前 5 个候选行：

| 候选证据筛选策略 | 第 1 行命中 | 前 5 行至少命中 1 行 | 前 5 行标注证据占比（按案平均） |
| :--- | :---: | :---: | :---: |
| 从日志末尾倒查 | 0 / 17 | 12 / 17 | 22.4% |
| 优先 `error / fail / exception / assert` | 0 / 17 | 13 / 17 | 28.2% |
| 复合正则诊断规则（文件行号 / 异常类型 / 规则码） | 12 / 17 | 15 / 17 | 47.1% |
| **观微逻辑回归排序器（22 维特征）** | **16 / 17** | **16 / 17** | **49.4%** |

> 说明：首批带上下文候选片段字符数中位数占完整日志的 **7.76%**；该表衡量检索排序层的跨仓库表现，完整端到端 API 对照可通过 `evals.compare_ci --live` 在可用网络环境下复现。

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

### 2. 启用混合检索文档问答

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[knowledge]"
.\.venv\Scripts\python.exe -m scripts.setup_knowledge
.\.venv\Scripts\python.exe -m guanwei.ingestion.build_index examples/knowledge
```

打开 <http://127.0.0.1:8000/knowledge>，可试问「数据库连接池耗尽时应该检查哪些指标？」：
- **仅检索**：返回双路召回融合及 BGE 精排后的来源片段与出处。
- **生成回答**：以 SSE 流式返回逐行带引用编号的结论；证据不足时显式拒答。

---

## 测试与验证

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[test,graph,knowledge,train]"
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m evals.compare_ci --case 108
npm ci
npm run lint
```

> 运行时产生的任务数据库、版本化索引与下载模型保存在 `.cache/`，本地凭证保存在 `.secrets/`（均已纳入 `.gitignore`）。
