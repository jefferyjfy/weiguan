<div align="center">

<p>
  <a href="README.md">简体中文</a> | <strong>English</strong> | <a href="README.ja.md">日本語</a>
</p>

<h1>🔍 Weiguan Agent (观微)</h1>

<p>
  <strong>Multi-Agent CI Failure & Backend Incident Troubleshooting System with Verifiable Hybrid RAG</strong>
</p>

<p>
  Filters out <strong>99%</strong> of noisy build logs while preserving exact line numbers,<br/>
  runs <strong>Log Analysis · Local Git Diff · Ops Runbooks</strong> in parallel via LangGraph,<br/>
  refuses out-of-scope questions instead of hallucinating, and gates external tickets behind human approval.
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

<img src="docs/images/guanwei_01_five_layer_overview.png" alt="Weiguan Agent Five-Layer Architecture and Three Use Cases" width="920" />

</div>

---

## Why Weiguan?

> **Dumping 10,000+ raw log lines straight into an LLM is slow, expensive, and invites hallucinated commands.**

When a CI pipeline turns red or a backend service throws `502`, engineers rarely struggle with the two-line fix — they burn time manually stitching three disconnected sources together:

1. **Noisy, bloated logs**: Progress bars, ANSI escape codes, and routine healthchecks bury the actual fatal exception.
2. **Missing code context**: Logs show a file path and line number, but you still have to inspect `git blame` and recent commits to see what changed.
3. **Unsafe LLM guesses**: Without grounded runbooks, citation verification, and human-in-the-loop (HITL) approval, LLMs invent flags or trigger unintended write actions.

**Weiguan connects the full workflow through three practical entry points**:
- **Automated CI Failure Triage**: Receives HMAC-signed `GitHub Webhook` events on build failure, denoises logs, correlates recent `Git` commits, and drafts an issue for human review.
- **Proactive Service Health Monitoring**: Async background probes watch backend endpoints, open deduplicated incidents, dispatch signed Feishu alert cards via a transactional outbox, and auto-queue diagnosis.
- **Interactive Workbench & IDE MCP Server**: Watch live `SSE` progress in the web UI, or mount the zero-dependency `JSON-RPC 2.0 stdio` `MCP` server directly inside `Cursor` or `Claude Desktop`.

---

## How Raw Logs Are Cleaned & Queued (5-Step Pipeline)

<p align="center">
  <img src="docs/images/guanwei_02_cleaning_and_queue.png" alt="Five-Step Log Cleaning Pipeline and PostgreSQL Outside-Transaction Queue" width="920" />
</p>

Every noisy log passes through five deterministic safeguards before reaching any LLM:

1. **Redis Flood Guard**: Atomic `Lua` scripts enforce sliding-window rate limits and `Idempotency-Key` deduplication (returning `HTTP 409` on payload mismatch), while `SET NX EX` debounces alert storms.
2. **Line-Preserving Multi-Line Secret Redaction**: Masks private key blocks, `Bearer` tokens, DB DSNs, and cookies while keeping every original `\n` intact — physical line numbers `L1..L10000` remain `100%` aligned for downstream line-window reads.
3. **PostgreSQL Outbox & Outside-Transaction Queue**: Writes the incident (guarded by a partial unique index), diagnosis task, and pending alert in one short atomic transaction. Workers claim jobs via `SELECT ... FOR UPDATE SKIP LOCKED` and **immediately commit before calling the LLM**, keeping DB connection pools free during 10–30s model calls.
4. **Drain Prefix-Tree Deduplication**: Strips ANSI codes and progress bars, masks volatile timestamps/IPs/UUIDs, and folds repetitive log bursts (~`99%` irrelevant lines removed).
5. **Multi-Language Stack Extraction & Tail-Causal Ranking**: Extracts traces across `Python`, `Java`, `Go`, `Rust`, `C++/CMake`, `TS/Node`, generic compiler diagnostics, and `TAP` test output; keeps both earliest and tail-most fatal occurrences and ranks blocks by severity, user-repo code priority, and proximity to process exit (`80%+` input tokens saved).

---

## Parallel Multi-Agent Execution, ReAct Self-Repair & Safe Closing

<p align="center">
  <img src="docs/images/guanwei_03_react_loop_and_closing.png" alt="LangGraph Parallel Sub-Agents, Bounded ReAct Self-Repair Loop, and Safe Closing Gates" width="920" />
</p>

Once the denoised evidence packet is checkpointed, `LangGraph Send` fans out to **3 parallel specialist sub-agents**:

- **Log Analysis Sub-Agent (Bounded 4-Turn ReAct + Schema Self-Repair)**: Calls read-only `search_logs` and `read_log_window`. When an LLM emits malformed JSON arguments, the validator catches `SearchArgumentError`, injects a structured correction message, and locks `tool_choice="required"` on the next turn so the model fixes its parameters and retries. Two consecutive invalid attempts or hitting the 4-turn cap safely triggers a fuse instead of looping.
- **Git Diff Sub-Agent**: Uses `subprocess.run(..., shell=False)` with `--` separator (blocking shell/flag injection) to inspect `git blame` and recent diffs on candidate source files.
- **Knowledge Search Sub-Agent (3-Way Source Router + Calibrated Rerank)**: Routes live incident/queue state to `PostgreSQL`, live code to local `Git` (**blocking raw source files from vector ingestion** so indexes never go stale), and ops runbooks to `Milvus + BM25` (`0.2 / 0.8` weighted RRF). Local `BGE ONNX Reranker` enforces a `>= 0.5` out-of-scope gate and applies a Stage-1 rank prior in the high-score saturation zone; empty first-pass hits trigger one automatic query-rewrite retry.

**Four final safety gates close the loop**:
1. **Supervisor Convergence & Crash Resume**: Cross-checks log line numbers `L<n>`, `Git` commits, and runbooks. Every node writes to `task_checkpoints` so workers resume after restarts without re-paying tokens, and `SSE` clients replay missed steps via `Last-Event-ID`.
2. **Pre-Stream Verbatim Citation Verification**: Buffers drafts (up to 8 lines), validates citation indices, and verifies verbatim substring matches (`<= 120` chars) against retrieved sources before streaming SSE chunks; unverified drafts cleanly become refusals.
3. **Human-in-the-Loop (HITL) Ticket Approval**: The agent only stages `pending` drafts. Only after a human clicks Approve (atomically claimed via `WHERE state='pending'`) does Weiguan call the `GitHub Issues API` or trigger a recovery health probe.
4. **Confirmed Long-Term Memory**: Only human-approved root causes are stored in long-term memory by normalized error signature, preventing unverified LLM hallucinations from poisoning future diagnoses.

---

## Three-Layer Benchmark Results

> All numbers are reproducible locally from public datasets and deterministic replay suites — public benchmarks and constructed regression tests are reported separately.

| Evaluation Layer & Dataset | Accuracy & Recall Metrics | Measured Result |
| :--- | :--- | :--- |
| **Log Localization · `LogChunks` Real Python CI (30 cases)** | `Block Hit@1` / Case Hit Rate / Noise Filtered | **`96.67%`** / **`100.00%`** / **`98.94%`** filtered (`98.61%` tokens saved) |
| **Log Localization · `LogChunks` Multi-Lang 77 Repos (151 sampled)** | `Block Hit@1` / `Hit@5` / Case Hit Rate / `MRR@5` | **`65.56%`** / **`82.12%`** / **`83.44%`** / `0.721` (`98.55%` filtered) |
| **Hybrid RAG · 70 Open-Source Ops Docs (110 frozen queries)** | `Hit@1` / `Hit@5` / `MRR@5` / Gate Accuracy (`>=0.5`) | **`82.50%`** (Exact `85.0%` · Semantic `80.0%`) / **`91.25%`** / **`0.8635`** / **`96.36%`** (False refusal `1.25%`) |
| **Trajectory & Routing · 30 Queries + Fault Injection** | 3-Way Routing Accuracy / Code-Gate Block / 1-Turn Self-Repair | **`100.00%`** / **`100.00%`** / **`100.00%`** |
| **Grounding & Regression · 40 SSE Replays + 16 Regression Cases** | Forged Citation Block / Line Invariance / Root-Cause Acc / Tests | **`100.00%`** (22/22) / **`100.00%`** / **`97.92%`** / **`348 passed`** |

---

## Quick Start

### Option 1: Full 5-Layer Stack with Docker Compose

```bash
cp .env.example .env
# Fill in your LLM API key (plus optional GitHub / Feishu config)
docker compose up -d
```

Open `http://127.0.0.1:8000` for the troubleshooting workbench and `http://127.0.0.1:8000/monitor` for live health probes and incidents.

### Option 2: Zero-Container Local Development & Verification

When external `PostgreSQL`, `Redis`, or `Milvus` containers are not running, Weiguan automatically falls back to local `SQLite WAL` and in-memory guards:

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e ".[test,graph,knowledge]"
python -m guanwei.ingestion.build_index examples/knowledge
python -m pytest -q
python -m evals.agent_accuracy_benchmark
```

---

<details>
<summary><strong>📂 Repository Structure & Key Endpoints</strong></summary>

- `guanwei/interfaces/`: FastAPI gateway, `GET /tasks/{id}/events` (`Last-Event-ID` SSE), `POST /webhooks/github`, `python -m guanwei.interfaces.mcp_server` (`JSON-RPC 2.0 stdio`).
- `guanwei/security/`: `Redis Lua` sliding-window rate limiting, idempotency, alert debouncing, line-preserving multi-line secret redaction, audit log.
- `guanwei/agent/`: `LangGraph` 5-node parallel orchestrator, bounded 4-turn `ReAct` self-repair sub-agent, HITL approval execution, SSE verbatim grounding verifier.
- `guanwei/retrieval/`: 3-way authoritative source router, Drain log denoiser & tail-causal ranker, `BM25 + Milvus` RRF + calibrated `BGE ONNX` reranker.
- `guanwei/storage/` & `guanwei/tasks/`: `PostgreSQL` outbox + `SKIP LOCKED` outside-transaction queue + `task_checkpoints` resume + `SQLite WAL` local fallback.
- `evals/` & `tests/`: 3-layer accuracy benchmark (`evals/agent_accuracy_benchmark.py`), trajectory replay, RAG ablation, and `348` pytest cases.

</details>

---

## License

Released under the [MIT License](LICENSE).
