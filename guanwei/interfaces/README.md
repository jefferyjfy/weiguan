# 观微 Agent 接口与代码导航

双击根目录的 `Start-Agent.cmd` 启动 `guanwei.main`。Uvicorn 加载 `guanwei.interfaces.api:app`。本页模块路径均相对于 `guanwei/`。

## 日志诊断

| 环节 | 模块 | 职责 |
|---|---|---|
| 提交 | `interfaces/api.py` | 校验 `POST /tasks` 的输入，返回 HTTP 202 和任务编号 |
| 调度 | `storage/task_store.py`、`tasks/worker.py` | 在 SQLite 入队，线程原子领取，提交事务后处理任务 |
| 编排 | `agent/orchestrator.py`、`memory/state.py` | `run_agent()` 维护单次任务的上下文和工具调用轨迹 |
| 调用工具 | `tools/registry.py`、`executor.py`、`log_search.py` | `search_logs` 按子串搜索，`read_log_window` 读取指定行前后的日志。参数有误且剩余轮次足够时，给模型一次修正机会 |
| 查询排查卡 | `retrieval/runbooks.py` | 根据问题和命中行查询内置卡片，给模型提供排查建议 |
| 查询结果 | `interfaces/api.py` | `GET /tasks/{task_id}` 返回状态和结果，`GET /tasks/{task_id}/events` 推送状态 |

默认 `preview=true`，不请求大模型。普通日志模式（`ci=false`）预览排查卡，正式诊断（`preview=false`）至少调用一次日志工具。SQLite 在本机保存提交的脱敏日志和任务结果，`history` 和 `trace` 属于单次调查。

### CI 日志

设置 `ci=true` 后，系统按加上 `L1` 等行号后的日志字符数选择路径。默认阈值是 `config.py` 中的 `CI_FULL_TEXT_CHARS = 6000`。

| 路径 `ci_route` | 预览显示的首轮日志 `ci_evidence` | 正式诊断 |
|---|---|---|
| `full`，不超过阈值 | 带行号的全文 | 调用模型一次，不调用搜索工具 |
| `ranked`，超过阈值 | 逻辑回归根据多语言诊断格式、模板频次和邻行特征，从本次日志选出最多 5 条不同的证据行，补上相邻行及步骤标题 | 模型可直接回答，也可搜索或按行号扩读。两种操作共用 3 次调用额度 |

预览时 `model_calls` 为 0。正式诊断的 `model_calls` 记录模型调用次数，`tool_calls` 列出搜索或窗口读取记录，允许为空。正式诊断会将脱敏后的问题、首轮日志内容和后续工具结果发送给 OpenAI。

## 文档问答

离线先由 `ingestion/documents.py` 提取原文和位置并切片，再由 `ingestion/build_index.py` 的 `build()` 用同一片段 ID 写入 SQLite 和 ChromaDB。`storage/knowledge_index.py` 提供分词和持久化客户端，`models/rag_models.py` 提供向量编码与精排。

网页 `interfaces/knowledge.html` 向 `interfaces/knowledge_api.py` 发送请求。文档问答直接响应，不经过日志任务队列。

| 接口 | 调用顺序与返回值 |
|---|---|
| `POST /knowledge/search` | `lookup()` 调用 `resolve_query()` 和 `retrieval/hybrid_search.py` 的 `search()`，返回召回排名与入选原文 |
| `POST /knowledge/answer` | 检索后生成草稿，检查每条结论的引用编号，再让模型对照被引用的原文核验。整份草稿通过后才用 SSE 返回结论和对应来源 |

请求必填 `question`。API 可传 `standalone_query` 指定独立问题，或传 `rewrite=true` 和 `history` 请求 OpenAI 改写。网页默认只提交问题。生成答案会向 OpenAI 发送问题与入选原文。

ChromaDB 的 HNSW 按向量相似度找文档片段，SQLite FTS5 的 BM25 按词项匹配找同一批片段。两路各取最多 50 条，按排名做加权 RRF 融合（向量 0.6，BM25 0.4），去重后最多 30 条交给 BGE 重排。默认只保留得分达到 `GUANWEI_RAG_THRESHOLD`（默认值 `0.5`）的前 5 个片段。CI 的逻辑回归只处理日志行，文档的两路排名均由本次提问决定。

问答遇到没有片段过线、无效引用、草稿拒答或结论缺乏原文支持时，会按原问题改写查询，最多补查一次本地知识库。改写结果相同时复用已有片段。第二轮仍缺证据时返回“知识库中没有足够证据回答这个问题。”核验模型须给出每条引用的原文摘录，程序逐条核对摘录。核验回复格式错误时允许纠正一次，持续异常或模型服务不可用时返回错误。网页只显示最终来源和已通过核验的回答。每次模型调用均计入调用者预算。

## 线程配置与验证

`tasks/lifecycle.py` 启动时将残留的 `running` 任务标为 `failed`，保留 `queued` 任务。使用单个服务进程。任务线程数允许 1–64，依次采用启动参数、环境变量 `AGENT_WORKER_COUNT` 或 `config.py` 默认值 10。修改后重启，不要通过增加 Uvicorn 进程数来调整任务并发度。

在项目根目录运行以下命令。

```powershell
.\Start-Agent.cmd --task-workers 5
# 离线回归与单次诊断预览
.\.venv\Scripts\python.exe -m unittest tests.test_agent_app tests.test_knowledge tests.test_openai_context
.\.venv\Scripts\python.exe -m guanwei.interfaces.cli --dry-run
# 启动本地服务后，回放合成示例
python -m evals.run_eval --case 145 --preview
```
