# 观微 Agent

观微是一个在本机运行的日志诊断与文档问答工具。日志页可以提交故障问题、查看排查依据和行号。文档页支持在 Markdown、Word 和文字版 PDF 中检索，并生成带出处的回答。

## Windows 快速开始

在仓库根目录打开 PowerShell，使用 Python 3.12 创建环境。

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\Start-Agent.cmd
```

浏览器会打开 <http://127.0.0.1:8000/>。选择内置的合成 CI 示例并提交预览，就能看到模型将收到的日志或证据片段。预览在本地完成。命令行也可以试用 `python -m guanwei.interfaces.cli --dry-run`（在已激活的虚拟环境中运行）。

正式诊断需要通过 `OPENAI_API_KEY` 配置凭证，或运行 `python -m scripts.set_local_key` 在本机隐藏输入。通过 `OPENAI_MODEL` 选择账户可用的模型。正式诊断会把选中的日志或证据发送到 OpenAI API。

## 日志诊断和文档问答

- **日志诊断**。客户端向 `POST /tasks` 提交问题和日志，获得任务编号后可轮询结果或订阅事件。任务保存在本地 SQLite。默认启动 10 个工作线程，可通过 `AGENT_WORKER_COUNT` 或 `--task-workers` 调整。
- **CI 诊断**。加上行号后最多 6,000 个字符的日志全文进入分析。超过阈值时先在本地排序候选证据，模型按需搜索原日志，最多三次。
- **文档问答**。安装下列依赖、下载检索模型并为示例文档建库后，在 <http://127.0.0.1:8000/knowledge> 试问“数据库连接池耗尽时应该检查哪些指标？”。“仅检索”返回来源与片段，“生成回答”会把问题和命中片段发送到模型。

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[knowledge]"
.\.venv\Scripts\python.exe -m scripts.setup_knowledge
.\.venv\Scripts\python.exe -m guanwei.ingestion.build_index examples/knowledge
```

## 验证

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[test,graph,knowledge,train]"
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m evals.compare_ci --case 108
npm ci
npm run lint
```

运行时产生的任务、索引、下载模型位于 `.cache/`，本地凭证位于 `.secrets/`。这两个目录都由 Git 忽略。
