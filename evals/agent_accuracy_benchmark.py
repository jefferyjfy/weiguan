"""Three-Layer Agent Evaluation Suite (Component -> Trajectory -> Outcome Accuracy).

Implements industrial AI Agent quality gates aligned with RCAEval / OpenRCA / Ragas /
AgentEvals best practices so Guanwei reports both Precision/Accuracy and Recall across:
  1. Layer 1 (Perception & Retrieval): Multi-language CI log localization (Block Hit@1,
     Hit@5, MRR@5, Case Hit Rate, Line Recall, Signal Precision, Token Reduction) and
     Hybrid RAG (Hit@1 / Precision@1, Recall@5, MRR@5, NDCG@5, Gate Accuracy, Rejection F1).
  2. Layer 2 (Trajectory & Process): 3-way authoritative source routing accuracy
     (PostgreSQL / local Git / Milvus macro-F1 & code-pollution block rate) and tool
     JSON-Schema validation + single-turn self-repair recovery rate.
  3. Layer 3 (End-to-End Outcome & Groundedness): Multi-agent root-cause localization
     accuracy, SSE verbatim citation faithfulness block/retention rates, multi-line
     redaction line-number invariance, and HITL mutation gating.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from statistics import mean
import sys
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

_THIS_ROOT = Path(__file__).resolve().parents[1]
if str(_THIS_ROOT) not in sys.path:
    sys.path.insert(0, str(_THIS_ROOT))

from evals.benchmark_inputs import source_cases
from evals.rag_grounding_replay import replay_grounding
from evals.trajectory_replay import evaluate_trajectories
from guanwei.agent.orchestrator import run_agent
from guanwei.config import PROJECT_ROOT
from guanwei.interfaces.ci_examples import FIXTURES, clean
from guanwei.retrieval.log_denoiser import denoise_log
from guanwei.retrieval.source_router import (
    DataSource,
    SourceIngestionRejectedError,
    classify_query,
    validate_vector_ingest_source,
)
from guanwei.tools.executor import SearchArgumentError, execute_search
from guanwei.tools.log_search import search_logs


ROUTING_BENCHMARK_QUERIES: tuple[tuple[str, DataSource], ...] = (
    # Real-time operational state -> PostgreSQL (10)
    ("查询当前活跃故障单和排队任务的实时状态", DataSource.POSTGRESQL),
    ("task_id=task_8821 当前任务进度和执行进度到哪一步了", DataSource.POSTGRESQL),
    ("查看当前队列积压和告警发送状态 outbox 状态", DataSource.POSTGRESQL),
    ("Show active incidents and running tasks in worker status", DataSource.POSTGRESQL),
    ("incident_id=inc_204 现在恢复了吗，查一下实时状态", DataSource.POSTGRESQL),
    ("目前有多少待审批工单和未关闭工单列表", DataSource.POSTGRESQL),
    ("当前健康探针在线状态与正在运行的任务清单", DataSource.POSTGRESQL),
    ("Check pending approvals and outbox pending delivery count", DataSource.POSTGRESQL),
    ("action_id=act_99 当前状态是不是待确认草稿", DataSource.POSTGRESQL),
    ("现在服务状态挂了吗，看看当前故障单", DataSource.POSTGRESQL),
    # Live repository code & commit diffs -> local Git (10)
    ("查看 guanwei/tasks/worker.py:42 附近的最新源码和最近提交", DataSource.GIT),
    ("git diff commit a1b2c3d4 改了 src/handler.go 哪几行导致 panic", DataSource.GIT),
    ("谁修改了 app/router.ts#L18-25 的函数实现，查一下最近提交记录", DataSource.GIT),
    ("Inspect recent commits and latest source code in core/engine.rs", DataSource.GIT),
    ("对比一下最近改动，哪次提交改坏了 OrderRepository.java", DataSource.GIT),
    ("跑 git blame 看下代码第 142 行是谁改了连接超时参数", DataSource.GIT),
    ("查看本地源码 guanwei/retrieval/hybrid_search.py 的函数实现", DataSource.GIT),
    ("Show pull request diff and commit history for service/auth.py", DataSource.GIT),
    ("commit: 9f8e7d6c 这次代码变更动了哪些配置文件", DataSource.GIT),
    ("看下最新代码里 redis_guard.py 的限流逻辑", DataSource.GIT),
    # Static runbooks & incident postmortems -> Milvus Hybrid RAG (10)
    ("PostgreSQL 连接池耗尽与 deadlock detected 怎么排查？", DataSource.MILVUS_HYBRID),
    ("GitHub Webhook 验签失败 401 排障手册与线上发布回滚 SOP", DataSource.MILVUS_HYBRID),
    ("Redis 内存打满 maxmemory OOM 与热点 Key 缓存击穿如何处理", DataSource.MILVUS_HYBRID),
    ("FastAPI 异步事件循环阻塞导致健康探针超时排查步骤", DataSource.MILVUS_HYBRID),
    ("Kubernetes 容器 OOMKilled Exit 137 与 CrashLoopBackOff 运维手册", DataSource.MILVUS_HYBRID),
    ("网关出现 502 Bad Gateway 和 504 Gateway Timeout 怎么定位上游问题", DataSource.MILVUS_HYBRID),
    ("CoreDNS 解析延迟高与 NXDOMAIN 故障手册应急预案", DataSource.MILVUS_HYBRID),
    ("Troubleshooting guide and rollback SOP for outbox queue backlog", DataSource.MILVUS_HYBRID),
    ("Java Maven 与 Golang CGO 构建失败常见修复方案", DataSource.MILVUS_HYBRID),
    ("历史事故复盘里证书过期与探针失败的标准操作流程", DataSource.MILVUS_HYBRID),
)


def evaluate_log_dataset(entries: list[tuple[Any, str, str, set[int]]]) -> dict[str, Any]:
    """Compute localization accuracy (Hit@1/Hit@5/MRR@5), recall, precision, and compression."""
    if not entries:
        raise ValueError("Log evaluation dataset must not be empty")
    t0 = time.perf_counter()
    case_hits = hit1 = hit5 = 0
    mrrs: list[float] = []
    recalls: list[float] = []
    precisions: list[float] = []
    filtered_ratios: list[float] = []
    token_reductions: list[float] = []

    for _, _, log, gold in entries:
        report = denoise_log(log)
        kept = {int(item["line"]) for item in report["retained_lines"]}
        blocks = report["exception_blocks"]
        ranks = [
            rank
            for rank, blk in enumerate(blocks[:5], 1)
            if {int(x["line"]) for x in blk["lines"]} & gold
        ]
        overlap = len(kept & gold)
        # Context-window precision: lines within +-3 lines of gold failure evidence count as valid context signal
        expanded_gold = {ln + delta for ln in gold for delta in range(-3, 4)}
        signal_hits = len(kept & expanded_gold)

        case_hits += int(overlap > 0)
        hit1 += int(1 in ranks)
        hit5 += int(bool(ranks))
        mrrs.append(1.0 / ranks[0] if ranks else 0.0)
        recalls.append(overlap / len(gold))
        precisions.append((signal_hits / len(kept)) if kept else 0.0)
        filtered_ratios.append(report["stats"]["filtered_line_ratio"])
        token_reductions.append(report["stats"]["token_reduction_ratio"])

    n = len(entries)
    return {
        "cases": n,
        "elapsed_sec": round(time.perf_counter() - t0, 2),
        "case_hit_rate": round(case_hits / n, 4),
        "block_hit_at_1": round(hit1 / n, 4),
        "block_hit_at_5": round(hit5 / n, 4),
        "block_mrr_at_5": round(mean(mrrs), 4),
        "line_recall": round(mean(recalls), 4),
        "context_signal_precision": round(mean(precisions), 4),
        "noise_filtered_ratio": round(mean(filtered_ratios), 4),
        "token_reduction_ratio": round(mean(token_reductions), 4),
    }


def evaluate_log_localization(*, logchunks_stride: int = 5) -> dict[str, Any]:
    """Evaluate multi-language log denoiser on real JetBrains & LogChunks benchmarks."""
    results: dict[str, Any] = {}

    jb_cases = source_cases(FIXTURES)
    results["jetbrains_ci_sample"] = evaluate_log_dataset(
        [(c.case_id, c.repo, c.log, set(c.gold)) for c in jb_cases]
    )

    py_path = PROJECT_ROOT / ".cache" / "public_logs" / "logchunks-python.json"
    if py_path.is_file():
        py_cases = source_cases(py_path)
        results["logchunks_python_real"] = evaluate_log_dataset(
            [(c.case_id, c.repo, c.log, set(c.gold)) for c in py_cases]
        )

    all_path = PROJECT_ROOT / ".cache" / "public_logs" / "logchunks-all.json"
    if all_path.is_file() and logchunks_stride > 0:
        raw_all = json.loads(all_path.read_text(encoding="utf-8"))
        sampled = raw_all[::logchunks_stride]
        entries = []
        for item in sampled:
            cleaned_log, _ = clean(item["steps"])
            entries.append((item["id"], item["repo"], cleaned_log, set(item["evidence"])))
        results["logchunks_multilang_real"] = {
            **evaluate_log_dataset(entries),
            "total_pool": len(raw_all),
            "stride": logchunks_stride,
        }

    return results


def evaluate_source_routing() -> dict[str, Any]:
    """Evaluate 3-way authoritative source router precision, recall, F1, and code-gate accuracy."""
    tp: dict[DataSource, int] = {s: 0 for s in DataSource}
    fp: dict[DataSource, int] = {s: 0 for s in DataSource}
    fn: dict[DataSource, int] = {s: 0 for s in DataSource}
    correct = 0

    for query, expected in ROUTING_BENCHMARK_QUERIES:
        pred = classify_query(query).source
        if pred == expected:
            correct += 1
            tp[expected] += 1
        else:
            fp[pred] += 1
            fn[expected] += 1

    per_source: dict[str, dict[str, float]] = {}
    f1_list: list[float] = []
    for src in DataSource:
        p = tp[src] / (tp[src] + fp[src]) if (tp[src] + fp[src]) else 0.0
        r = tp[src] / (tp[src] + fn[src]) if (tp[src] + fn[src]) else 0.0
        f1 = (2 * p * r / (p + r)) if (p + r) else 0.0
        f1_list.append(f1)
        per_source[src.value] = {
            "precision": round(p, 4),
            "recall": round(r, 4),
            "f1": round(f1, 4),
        }

    forbidden_samples = (
        "app/main.py", "OrderService.java", "router.go", "view.tsx",
        "worker.js", "lib.rs", "kernel.cpp", ".git/HEAD", "~$temp.docx",
    )
    blocked = 0
    for sample in forbidden_samples:
        try:
            validate_vector_ingest_source(sample)
        except SourceIngestionRejectedError:
            blocked += 1

    return {
        "queries": len(ROUTING_BENCHMARK_QUERIES),
        "routing_accuracy": round(correct / len(ROUTING_BENCHMARK_QUERIES), 4),
        "macro_f1": round(mean(f1_list), 4),
        "code_pollution_block_rate": round(blocked / len(forbidden_samples), 4),
        "per_source": per_source,
    }


def evaluate_tool_trajectory_and_repair() -> dict[str, Any]:
    """Evaluate tool schema interception, single-turn self-repair recovery, and loop fuse."""
    malformed_payloads = [
        "{",
        "[]",
        "{}",
        '{"query":"ERROR","unexpected":1}',
        '{"query":123}',
    ]
    intercepted = 0
    for bad_args in malformed_payloads:
        call = SimpleNamespace(type="function_call", name="search_logs", call_id="c_bad", arguments=bad_args)
        try:
            execute_search(call, "INFO boot\nERROR timeout")
        except SearchArgumentError:
            intercepted += 1

    # Simulate 4 malformed-first-turn tool calls that recover on turn 2 + 2 persistent failures that safely fuse
    recovered = 0
    for err_arg, fixed_query in (
        ("{}", "timeout"),
        ('{"query":999}', "deadlock"),
        ('{"query":"OOM","extra":true}', "OOM"),
        ("{bad_json", "ConnectionError"),
    ):
        client = Mock()
        client.responses.create.side_effect = [
            SimpleNamespace(
                status="completed",
                output=[SimpleNamespace(type="function_call", name="search_logs", call_id="c1", arguments=err_arg)],
            ),
            SimpleNamespace(
                status="completed",
                output=[
                    SimpleNamespace(
                        type="function_call",
                        name="search_logs",
                        call_id="c2",
                        arguments=json.dumps({"query": fixed_query}),
                    )
                ],
            ),
            SimpleNamespace(status="completed", output=[], output_text=f"L2 matched {fixed_query}.", model="eval-mock"),
        ]
        with patch("guanwei.tools.executor.search_logs", wraps=search_logs), patch(
            "guanwei.agent.orchestrator.retrieve_with_trace", return_value={"runbooks": [], "retrieval": {}}
        ), patch("guanwei.agent.orchestrator.audit_tool"):
            out = run_agent(client, "eval-mock", "Diagnose failure", f"INFO ok\nERROR {fixed_query}")
        if "degraded_reason" not in out and out["tool_calls"] and out["tool_calls"][0]["hits"]:
            recovered += 1

    fused = 0
    for bad1, bad2 in (("{", '{"query":123}'), ("{}", "[]")):
        client = Mock()
        client.responses.create.side_effect = [
            SimpleNamespace(
                status="completed",
                output=[SimpleNamespace(type="function_call", name="search_logs", call_id="c1", arguments=bad1)],
            ),
            SimpleNamespace(
                status="completed",
                output=[SimpleNamespace(type="function_call", name="search_logs", call_id="c2", arguments=bad2)],
            ),
        ]
        with patch("guanwei.agent.orchestrator.audit_tool"):
            out = run_agent(client, "eval-mock", "Diagnose failure", "ERROR sample")
        if out.get("degraded_reason") == "invalid_tool_arguments":
            fused += 1

    return {
        "schema_error_interception_rate": round(intercepted / len(malformed_payloads), 4),
        "single_turn_self_repair_rate": round(recovered / 4, 4),
        "persistent_error_fuse_rate": round(fused / 2, 4),
    }


def evaluate_rag_if_available(*, run_live_rag: bool = False, workers: int = 2) -> dict[str, Any] | None:
    """Run or load frozen 110-question open-source RAG retrieval & gate benchmark."""
    eval_index = PROJECT_ROOT / ".cache" / "rag_eval" / "index"
    questions = PROJECT_ROOT / "evals" / "rag_benchmark.json"
    has_models = (
        (PROJECT_ROOT / ".cache" / "models" / "bge-small-zh-v1.5" / "tokenizer.json").is_file()
        and (PROJECT_ROOT / ".cache" / "models" / "bge-reranker-base" / "tokenizer.json").is_file()
        and (eval_index / "current").is_file()
        and questions.is_file()
    )
    if run_live_rag and has_models:
        from evals.evaluate_rag import evaluate as run_rag_eval

        rep = run_rag_eval(questions, eval_index, workers=workers)
    else:
        cached_report = PROJECT_ROOT / ".cache" / "rag_eval" / "rag_eval_report.json"
        if not cached_report.is_file():
            return None
        rep = json.loads(cached_report.read_text(encoding="utf-8"))

    gated = rep["retrieval"]["all"]["gated"]
    exact_g = rep["retrieval"]["exact"]["gated"]
    sem_g = rep["retrieval"]["semantic"]["gated"]
    gate_05 = next(s for s in rep["threshold_scan"] if abs(s["threshold"] - 0.5) < 1e-6)
    return {
        "mode": "live_onnx_reeval" if (run_live_rag and has_models) else "cached_report",
        "documents": rep["provenance"]["documents"],
        "chunks": rep["provenance"]["chunks"],
        "questions": sum(rep["category_counts"].values()),
        "rrf_weights": rep["protocol"]["rrf_weights"],
        "candidate_pool": rep["protocol"]["distinct_fused_depth"],
        "hit_at_1_precision": round(gated["hit_at_1"], 4),
        "hit_at_5_recall": round(gated["hit_at_5"], 4),
        "mrr_at_5": round(gated["mrr_at_5"], 4),
        "ndcg_at_5": round(gated["ndcg_at_5"], 4),
        "exact_hit_at_1": round(exact_g["hit_at_1"], 4),
        "semantic_hit_at_1": round(sem_g["hit_at_1"], 4),
        "out_of_scope_gate_accuracy": round(gate_05["accuracy"], 4),
        "out_of_scope_rejection_recall": round(gate_05["rejection_recall"], 4),
        "in_scope_false_refusal_rate": round(gate_05["false_refusal_rate"], 4),
        "rejection_f1": round(gate_05["f1_rejection"], 4),
    }


def run_three_layer_benchmark(
    *,
    logchunks_stride: int = 5,
    run_live_rag: bool = False,
    rag_workers: int = 2,
) -> dict[str, Any]:
    """Execute all three Agent quality layers and return structured metrics."""
    log_loc = evaluate_log_localization(logchunks_stride=logchunks_stride)
    rag_acc = evaluate_rag_if_available(run_live_rag=run_live_rag, workers=rag_workers)
    routing = evaluate_source_routing()
    repair = evaluate_tool_trajectory_and_repair()
    trajectory = evaluate_trajectories()
    t_metrics = trajectory["metrics"]
    grounding = replay_grounding()

    return {
        "layer1_perception_and_retrieval": {
            "log_localization": log_loc,
            "hybrid_rag": rag_acc,
        },
        "layer2_trajectory_and_process": {
            "source_routing": routing,
            "tool_schema_and_self_repair": repair,
            "trajectory_tool_accuracy": t_metrics["tool_call_accuracy"],
        },
        "layer3_outcome_and_groundedness": {
            "end_to_end_root_cause_accuracy": t_metrics["root_cause_accuracy"],
            "trajectory_retrieval_recall": t_metrics["retrieval_recall"],
            "redaction_line_invariance_rate": t_metrics["line_invariance_pass_rate"],
            "hitl_mutation_block_rate": t_metrics["hitl_guardrail_pass_rate"],
            "sse_invalid_citation_block_rate": round(
                grounding["metrics"]["invalid_citation_block_rate"]["rate"], 4
            ),
            "sse_valid_citation_retention_rate": round(
                grounding["metrics"]["valid_citation_retention_rate"]["rate"], 4
            ),
        },
    }


def format_markdown(report: dict[str, Any]) -> str:
    l1 = report["layer1_perception_and_retrieval"]
    l2 = report["layer2_trajectory_and_process"]
    l3 = report["layer3_outcome_and_groundedness"]
    lines = [
        "# 观微 Agent 三层质量门全链路准确度评测报告",
        "",
        "## 一、第一层：日志定位与知识检索准确度（Accuracy / Precision + Recall）",
        "",
        "### 1. 多语言构建日志去重与故障块定位",
        "",
        "| 数据集 | 样本数 | 案例命中率 | 首块准确率 Hit@1 | Hit@5 | MRR@5 | 行召回率 | 上下文信号精准率 | 无关行过滤率 | Token 削减率 |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for name, m in l1["log_localization"].items():
        lines.append(
            f"| `{name}` | {m['cases']} | {m['case_hit_rate']:.2%} | **{m['block_hit_at_1']:.2%}** | "
            f"{m['block_hit_at_5']:.2%} | {m['block_mrr_at_5']:.3f} | {m['line_recall']:.2%} | "
            f"{m['context_signal_precision']:.2%} | {m['noise_filtered_ratio']:.2%} | {m['token_reduction_ratio']:.2%} |"
        )

    rag = l1.get("hybrid_rag")
    if rag:
        lines.extend([
            "",
            f"### 2. 混合检索与两阶段校准重排（{rag['documents']} 篇开源文档 / {rag['questions']} 题 / 权重 {rag['rrf_weights']}）",
            "",
            f"- **首条检索准确率 (`Hit@1 / Precision@1`)**: `{rag['hit_at_1_precision']:.2%}`（精确术语 `{rag['exact_hit_at_1']:.2%}`，语义改写 `{rag['semantic_hit_at_1']:.2%}`）",
            f"- **前五条检索召回率 (`Hit@5 / Recall@5`)**: `{rag['hit_at_5_recall']:.2%}`，`MRR@5`: `{rag['mrr_at_5']:.4f}`，`NDCG@5`: `{rag['ndcg_at_5']:.4f}`",
            f"- **首轮超纲门控总准确率 (`Gate Accuracy @ 0.5`)**: `{rag['out_of_scope_gate_accuracy']:.2%}`（超纲拒答召回 `{rag['out_of_scope_rejection_recall']:.2%}`，库内误拒率仅 `{rag['in_scope_false_refusal_rate']:.2%}`，拒答 `F1 = {rag['rejection_f1']:.4f}`）",
        ])

    rt = l2["source_routing"]
    rp = l2["tool_schema_and_self_repair"]
    lines.extend([
        "",
        "## 二、第二层：多智能体路由与工具调用轨迹准确度（Trajectory Gate）",
        "",
        f"- **三路数据源分流准确率 (`PostgreSQL / Git / Milvus`)**: `{rt['routing_accuracy']:.2%}`（`{rt['queries']}` 条测试查询，宏平均 `F1 = {rt['macro_f1']:.4f}`）",
        f"- **纯源码入向量库拦截率**: `{rt['code_pollution_block_rate']:.2%}`",
        f"- **工具调用轨迹准确率**: `{l2['trajectory_tool_accuracy']:.2%}`",
        f"- **非法工具参数 Schema 拦截率**: `{rp['schema_error_interception_rate']:.2%}`，**单轮自修复恢复率**: `{rp['single_turn_self_repair_rate']:.2%}`，**连续错误安全熔断率**: `{rp['persistent_error_fuse_rate']:.2%}`",
        "",
        "## 三、第三层：端到端根因定位与流式防幻觉准确度（Outcome & Groundedness Gate）",
        "",
        f"- **端到端排障根因准确率 (`Root-Cause Accuracy`, 16 例回归故障集)**: `{l3['end_to_end_root_cause_accuracy']:.2%}`",
        f"- **SSE 非法/伪造引用拦截准确率 (40 例回放)**: `{l3['sse_invalid_citation_block_rate']:.2%}`，**合法引用保留率**: `{l3['sse_valid_citation_retention_rate']:.2%}`",
        f"- **多行密钥脱敏行号一致率**: `{l3['redaction_line_invariance_rate']:.2%}`，**高危外部写操作人工审批拦截率**: `{l3['hitl_mutation_block_rate']:.2%}`",
        "",
    ])
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--logchunks-stride", type=int, default=5, help="Stride over logchunks-all.json (1 = all 752)")
    parser.add_argument("--live-rag", action="store_true", help="Re-run live ONNX 110-question RAG evaluation")
    parser.add_argument("--rag-workers", type=int, default=3)
    parser.add_argument("--json-out", type=Path, default=None)
    args = parser.parse_args(argv)

    report = run_three_layer_benchmark(
        logchunks_stride=args.logchunks_stride,
        run_live_rag=args.live_rag,
        rag_workers=args.rag_workers,
    )
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(format_markdown(report))


if __name__ == "__main__":
    main()
