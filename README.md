# 观微 Agent

观微可以持续监测服务健康状态，自动记录故障、收集日志线索并发送告警。你也可以手动提交日志进行诊断，或在 Markdown、Word 和文字版 PDF 中检索并生成带出处的回答。

## Windows 快速开始

在仓库根目录打开 PowerShell，使用 Python 3.12 创建环境。

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\Start-Agent.cmd
```

浏览器会打开 <http://127.0.0.1:8000/>。选择内置的合成 CI 示例并提交预览，就能看到模型将收到的日志或证据片段。预览在本地完成。命令行也可以试用 `python -m guanwei.interfaces.cli --dry-run`（在已激活的虚拟环境中运行）。

正式诊断需要通过 `OPENAI_API_KEY` 配置凭证，或运行 `python -m scripts.set_local_key` 在本机隐藏输入。通过 `OPENAI_MODEL` 选择账户可用的模型。正式诊断会把选中的日志或证据发送到 OpenAI API。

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

## 日志诊断和文档问答

- **日志诊断**。客户端向 `POST /tasks` 提交问题和日志，获得任务编号后可轮询结果或订阅事件。任务保存在本地 SQLite。默认启动 10 个工作线程，可通过 `AGENT_WORKER_COUNT` 或 `--task-workers` 调整。
- **CI 诊断**。加上行号后最多 6,000 个字符的日志全文进入分析。超过阈值时，本地逻辑回归依据多语言诊断格式、行位置、重复模板与邻行信号选出最多五个不同文本的锚点，并附上相邻行和步骤标题。模型可沿锚点扩读，也可用关键词寻找另一处证据。
- **文档问答**。安装下列依赖、下载检索模型并为示例文档建库后，在 <http://127.0.0.1:8000/knowledge> 试问“数据库连接池耗尽时应该检查哪些指标？”。“仅检索”返回来源与片段，“生成回答”会把问题和命中片段发送到模型。

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[knowledge]"
.\.venv\Scripts\python.exe -m scripts.setup_knowledge
.\.venv\Scripts\python.exe -m guanwei.ingestion.build_index examples/knowledge
```

调用 `POST /tasks` 时可带 `Idempotency-Key`。客户端为每次新操作生成一个随机键，超时重试复用原键。同一用户以相同键和内容重试时返回原任务号，修改问题、日志、预览或 CI 模式会返回 HTTP 409。不同用户可各自使用相同的键。诊断网页会在当前页面同内容重试时复用键，看到任务结束后再次点击会新建任务。

### 公开错误日志

在仓库根目录运行第一条命令导入数据，然后刷新日志诊断页，在“日志示例 → 公开日志片段”选择案例。第二条命令用完整的 Python 构建日志评测随附的证据排序器，第三条在命令行按原文件行号预览系统日志。

```powershell
.\.venv\Scripts\python.exe -m guanwei.ingestion.public_logs
.\.venv\Scripts\python.exe -m evals.evaluate_ci --source .cache/public_logs/logchunks-python.json
.\.venv\Scripts\python.exe -m guanwei.interfaces.cli --dry-run --log-file .cache/public_logs/loghub/Zookeeper_2k.log --start-line 545 --end-line 553
```

| 数据 | 导入内容 | 可以验证什么 |
| --- | --- | --- |
| LogChunks v1.0.0 | 797 份 Travis CI 构建日志，覆盖 80 个仓库、29 种主要开发语言。完整压缩包保存在 `.cache/public_logs/LogChunks.zip`。 | 其中全部 30 个 Python 案例转成独立的检索测试集。每份用作者标出的连续片段作参考，例如 scikit-learn 构建时 Conda 找不到指定版本的包。 |
| Loghub 2k 样本 | HDFS、ZooKeeper、Apache 各 2,000 行，原文件位于 `.cache/public_logs/loghub/`。 | 回放数据块读取告警、会话超时、Web 服务模块报错。样本包含正常事件。同一故障的证据需要用数据块 ID、会话 ID 或时间核对。 |

网页提供 4 段带来源的摘录，显示原文件行号。LogChunks 评测在每份完整日志前加一行步骤标题，将人工片段内的非空候选行映射到整理后的行号。标注仅用于评分。前五条中任一条落入人工片段即算该例命中。Loghub 样本用于回放，本次没有逐案根因标注。

旧版排序器在这 30 份日志上首条命中 11 例，前五条命中 20 例。作为对照，关键词基线前五条命中 25 例。按仓库看，旧版在 `scikit-learn/scikit-learn`、`nvbn/thefuck` 各命中 10/10，在 `vinta/awesome-python` 的外链检查中命中 0/10。每个分母代表构建次数。

LogChunks 由 Carolin Brandt、Annibale Panichella、Moritz Beller 发布，采用 CC BY 4.0。Loghub 的数据许可列明研究或学术用途，并要求保留来源和许可说明。导入时校验固定版本的 SHA-256，缓存目录附带 `NOTICE.txt` 和上游许可。[LogChunks 数据记录](https://zenodo.org/records/3632351) · [Loghub 数据及论文](https://github.com/logpai/loghub) · [Loghub 许可](https://github.com/logpai/loghub/blob/dd61d0952749ee7963bde24220d1be5ede023033/LICENSE)

## 验证

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[test,graph,knowledge,train]"
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m evals.evaluate_ci
.\.venv\Scripts\python.exe -m evals.compare_ci --case 108
npm ci
npm run lint
```

`evals.evaluate_ci` 在仓库自带的 5 个合成测试案例上比较随附排序器和三种规则基线。输出包含每例的前五条证据排名、首轮实际可见的标注行，以及样本和权重的 SHA-256。MRR@5 衡量第一条标注证据排得多靠前，Recall@5 衡量前五条覆盖了该案例多少标注行，再对案例取平均。两项都只评价日志检索。

自有案例可用 `--source 文件路径` 传入，格式见 `guanwei/interfaces/ci_examples.json`。已有评测库可使用 `--database inputs.sqlite --labels-dir labels`。程序只读打开 `cases` 表，按 `split='test'` 取日志，按案例 ID 与标注目录里的 JSON 对齐。每个测试 ID 只出现一次，例如 `{"108":{"lines":[2,4]}}`。

跨仓库基准使用安装了 `.[train]` 的 Python。下面两次运行分别对本地 JetBrains 和已整理的 LogChunks 数据做 5 折评测。同一 owner 的所有仓库始终分在同一折。监督模型和 TF-IDF 词表在每折重新拟合。生产权重单独按原始训练划分拟合。汇总表位于 `.cache/ci/benchmark_report.md`，对应的结构化结果位于同目录的 `benchmark_report.json`。

```powershell
python -m evals.benchmark_ci --database ../guanwei-agent/.cache/ci/inputs.sqlite --labels-dir ../guanwei-agent/evals/labels
python -m evals.benchmark_ci --source .cache/public_logs/logchunks-all.json
```

复核随附权重时，运行 `python -m evals.train_ci --database ../guanwei-agent/.cache/ci/inputs.sqlite --labels-dir ../guanwei-agent/evals/labels`。它在原始 51 例上训练，在训练 owner 内做 3 折验证以选择上下文特征缩放系数，随后评分 17 例留出日志。生成的候选权重位于 `.cache/ci/candidate_weights.json`。加上 `--v1-weights <原版权重文件>` 会额外生成 `.cache/ci/holdout_v1_v2.json`，便于核对新旧权重在同一留出划分上的表现。

### 运维知识库离线评测

在仓库根目录执行以下命令。首次准备会下载已固定版本的公开文档，依照清单校验 SHA-256，并在 `.cache/rag_eval/` 保存语料、署名和许可证。BGE 模型使用前文 `scripts.setup_knowledge` 准备的本机权重；首次准备完成后，可给第一条命令添加 `--offline` 复用原始文档缓存，后续各步均可离线运行。

```powershell
.\.venv\Scripts\python.exe -m evals.prepare_rag_corpus
.\.venv\Scripts\python.exe -m evals.build_rag_index
.\.venv\Scripts\python.exe -m evals.rag_gold
.\.venv\Scripts\python.exe -m evals.evaluate_rag --workers 3
```

`evals.build_rag_index` 调用服务的切片和建库代码，将新版本发布到独立的 `.cache/rag_eval/index/`。`evals.rag_gold` 核对题目标注与该版本的文档、位置和切片指纹。`evals.evaluate_rag` 在同一批候选上比较单路召回、融合、重排和阈值门控，并用固定的写手与核验员输出回放实际 SSE 发布逻辑。表格保存在 `.cache/rag_eval/rag_eval_report.md`，相邻 JSON 包含逐题结果，可按题号复核。

评测索引保留批量编码，将向量按切片顺序逐个写入 HNSW，同步阈值为 1。建库在系统临时目录完成；关闭数据库文件后，将完整索引复制到评测目录，再原子切换当前版本。报告记录索引代号、图文件和模型指纹，方便在独立进程中复核排名。

运行时产生的任务、索引、下载模型位于 `.cache/`，本地凭证位于 `.secrets/`。这两个目录都由 Git 忽略。

## Personal Agent 扩展能力（最小侵入模块）

- **标准 MCP Server（`guanwei/interfaces/mcp_server.py`）**：基于零额外依赖的 JSON-RPC 2.0 stdio 实现 Model Context Protocol，直接暴露 `search_knowledge`、`preview_ci_log`、`get_monitor_status`、`submit_diagnosis` 四个工具，支持 Cursor、Claude Desktop 等外部个人智能体直接挂载；所有输出均经过脱敏并写入审计日志。运行方式：`python -m guanwei.interfaces.mcp_server`。
- **跨任务长期记忆（`guanwei/memory/long_term.py`）**：在独立 SQLite 表 `agent_memories` 中仅沉淀**经人工确认的根因或显式运维偏好**（防止未核实幻觉自我污染记忆库）。通过 `GET/POST /memories` 管理，并在后台 Worker 诊断同服务或同操作人任务时按需召回 Top 3 脱敏历史参考。
- **Human-in-the-loop（HITL）审批闭环（`guanwei/agent/actions.py`、`guanwei/interfaces/actions_api.py`）**：对白名单建议动作（`rerun_probe`、`save_confirmed_memory`、`create_ticket_draft`）采用 `pending → approved → executed/failed` 严格单向状态机，通过 `POST /actions` 提案、`POST /actions/{id}/approve` 与 `/reject` 审批；批准阶段在 SQLite `BEGIN IMMEDIATE` 事务中原子抢占状态，杜绝并发重复执行并全程落审计。
