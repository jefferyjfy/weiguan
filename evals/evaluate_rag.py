"""Evaluate the production document retriever and citation gate against a frozen local index."""
import argparse
from collections import Counter, deque
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
import hashlib
from importlib.metadata import version
import json
import math
import os
from pathlib import Path
import platform
import sqlite3
from statistics import mean
import sys
from tempfile import NamedTemporaryFile
from uuid import UUID

from guanwei.config import PROJECT_ROOT
from guanwei.models.rag_models import ENCODER, MODELS, RANKER
from guanwei.retrieval import hybrid_search
from guanwei.security.redaction import redact
from guanwei.storage.knowledge_index import ROOT as DEFAULT_INDEX

EVAL_ROOT = PROJECT_ROOT / ".cache" / "rag_eval"
QUESTIONS = PROJECT_ROOT / "evals" / "rag_benchmark.json"
THRESHOLDS = tuple(n / 10 for n in range(1, 9))
DEFAULT_GATE = 0.5
METHODS = {
    "sparse": "BM25 only", "dense": "BGE Dense only",
    "fused": f"Hybrid RRF ({hybrid_search.DEFAULT_DENSE_WEIGHT}/{hybrid_search.DEFAULT_SPARSE_WEIGHT})",
    "reranked": "Hybrid RRF + BGE Reranker", "gated": "Hybrid RRF + BGE Reranker (≥0.5)",
}
RANK_METRICS = ("hit_at_1", "hit_at_5", "recall_at_5", "mrr_at_5", "ndcg_at_5")


def ranking_metrics(order, gold):
    """Binary chunk relevance. Duplicate results consume slots and gain credit at most once."""
    gold = set(gold)
    if not gold:
        raise ValueError("Ranking metrics require a nonempty gold set")
    seen, ranks = set(), []
    for rank, key in enumerate(order[:5], 1):
        if key in gold and key not in seen:
            ranks.append(rank)
        seen.add(key)
    dcg = sum(1 / math.log2(rank + 1) for rank in ranks)
    ideal = sum(1 / math.log2(rank + 1) for rank in range(1, min(5, len(gold)) + 1))
    return dict(hit_at_1=int(1 in ranks), hit_at_5=int(bool(ranks)), recall_at_5=len(ranks) / len(gold),
                mrr_at_5=1 / ranks[0] if ranks else 0.0, ndcg_at_5=dcg / ideal)


def gate_metrics(rows, threshold):
    """Classification positive = unanswerable; rejecting means no source survives the cutoff."""
    if not 0 <= threshold <= 1:
        raise ValueError("Invalid rerank threshold")
    correct_rejects = false_refusals = out_of_scope = answerable = 0
    for row in rows:
        top = row["max_score"]
        if top is not None and not 0 <= top <= 1:
            raise ValueError("Invalid reranker score")
        rejected = top is None or top < threshold
        if row["answerable"]:
            answerable += 1
            false_refusals += rejected
        else:
            out_of_scope += 1
            correct_rejects += rejected
    if not answerable or not out_of_scope:
        raise ValueError("Gate evaluation needs answerable and unanswerable questions")
    false_accepts = out_of_scope - correct_rejects
    rejection_recall = correct_rejects / out_of_scope
    false_refusal_rate = false_refusals / answerable
    return dict(threshold=threshold, correct_rejects=correct_rejects, false_refusals=false_refusals,
                false_accepts=false_accepts, true_accepts=answerable - false_refusals,
                rejection_recall=rejection_recall, false_refusal_rate=false_refusal_rate,
                accuracy=(correct_rejects + answerable - false_refusals) / (out_of_scope + answerable),
                f1_rejection=2 * correct_rejects / (2 * correct_rejects + false_refusals + false_accepts),
                balanced_accuracy=(rejection_recall + 1 - false_refusal_rate) / 2)


def summarize(rows):
    retrieval = {}
    for bucket in ("all", "exact", "semantic"):
        subset = [r for r in rows if r["answerable"] and (bucket == "all" or r["category"] == bucket)]
        if not subset:
            raise ValueError(f"No answerable examples in bucket {bucket}")
        retrieval[bucket] = {}
        for method in METHODS:
            scores = [ranking_metrics(r["top5"][method], r["gold_ids"]) for r in subset]
            retrieval[bucket][method] = {k: mean(s[k] for s in scores) for k in RANK_METRICS}
    scan = [gate_metrics(rows, t) for t in THRESHOLDS]
    # Descriptive optimum on this set. This does not reconfigure production.
    best = max(scan, key=lambda s: (s["balanced_accuracy"], -s["false_refusal_rate"], -s["threshold"]))
    return retrieval, scan, best["threshold"]


def _generation(index):
    index = index.resolve()
    default = DEFAULT_INDEX.resolve()
    if index == default or default in index.parents:
        raise ValueError("Use a separate evaluation index")
    folder = (index / UUID((index / "current").read_text().strip()).hex).resolve()
    if folder.parent != index or not (folder / "terms.db").is_file():
        raise ValueError("Evaluation generation missing or outside its root")
    return folder


def _hash_file(path):
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def provenance(folder, questions):
    db_path = folder / "terms.db"
    with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as db:
        count, documents = db.execute("SELECT COUNT(*), COUNT(DISTINCT source) FROM docs").fetchone()
        # Hash content in insertion order; the logical digest survives SQLite repacking.
        digest = hashlib.sha256()
        for row in db.execute("SELECT id, source, location, text FROM docs ORDER BY rowid"):
            digest.update(json.dumps(row, ensure_ascii=False).encode("utf-8") + b"\n")
    models = {name: {rel: _hash_file(MODELS / name / rel) for rel in ("tokenizer.json", "onnx/model_quantized.onnx")}
              for name in (ENCODER, RANKER)}
    manifest = folder / "rag_eval_build.json"
    build = json.loads(manifest.read_text(encoding="utf-8")) if manifest.is_file() else None
    if build and (build["generation"], build["documents"], build["chunks"]) != (folder.name, documents, count):
        raise ValueError("Published generation differs from the index build manifest")
    corpus_manifest = folder.parent.parent / "corpus_manifest.json"
    graph_files = sorted((folder / "vectors").glob("*/*.bin"))
    if build and not graph_files:
        raise ValueError("Benchmark HNSW graph was not persisted; rebuild with evals.build_rag_index")
    code = ("evals/evaluate_rag.py", "evals/rag_gold.py", "evals/rag_grounding_replay.py",
            "evals/build_rag_index.py", "guanwei/ingestion/build_index.py", "guanwei/ingestion/documents.py",
            "guanwei/retrieval/hybrid_search.py", "guanwei/storage/knowledge_index.py",
            "guanwei/models/rag_models.py", "guanwei/agent/grounding.py", "guanwei/agent/answer_generator.py")
    return dict(generation=folder.name, documents=documents, chunks=count,
                chunk_ids_and_text_sha256=digest.hexdigest(), questions_sha256=_hash_file(questions),
                build=build, corpus_manifest_sha256=_hash_file(corpus_manifest) if corpus_manifest.is_file() else None,
                models=models, hnsw_files_sha256={p.name: _hash_file(p) for p in graph_files},
                implementation_sha256={path: _hash_file(PROJECT_ROOT / path) for path in code},
                python=platform.python_version(),
                versions={p: version(p) for p in ("chromadb", "onnxruntime", "tokenizers", "jieba", "numpy")},
                sqlite_version=sqlite3.sqlite_version)


def retrieve(questions, root, workers):
    """One real rerank per query. Only CPU scoring runs in subprocesses; index reads stay local."""
    if workers == 1:
        for question in questions:
            yield hybrid_search.search(redact(question["query"]), root, threshold=0.0)
        return
    if workers < 1:
        raise ValueError("workers must be positive")

    def finish(item):
        result, future = item
        result["sources"] = future.result()
        return result

    queue = deque()
    with ProcessPoolExecutor(max_workers=workers) as pool:
        for question in questions:
            query = redact(question["query"])
            result, docs = hybrid_search.retrieve_candidates(query, root)
            queue.append((result, pool.submit(hybrid_search.rerank_candidates, query, docs, 0.0)))
            if len(queue) >= workers * 2:
                yield finish(queue.popleft())
        while queue:
            yield finish(queue.popleft())


def _corpus_language(question):
    sources = question.get("gold_sources") or []
    if not sources:
        return None
    text = " ".join(s.get("quote", "") for s in sources)
    return "zh" if any("\u4e00" <= ch <= "\u9fff" for ch in text) else "en"


def summarize_by_language(rows):
    buckets = {}
    for lang in ("zh", "en"):
        subset = [r for r in rows if r["answerable"] and r.get("corpus_language") == lang]
        if not subset:
            continue
        metrics = {}
        for method in METHODS:
            scores = [ranking_metrics(r["top5"][method], r["gold_ids"]) for r in subset]
            metrics[method] = {k: mean(s[k] for s in scores) for k in RANK_METRICS}
        buckets[lang] = {"count": len(subset), "retrieval": metrics}
    return buckets


def result_row(question, result):
    sources = result["sources"]
    top5 = {method: result[method][:5] for method in ("dense", "sparse", "fused")}
    top5["reranked"] = [s["id"] for s in sources]
    top5["gated"] = [s["id"] for s in sources if s["score"] >= DEFAULT_GATE]
    row = {"id": question["id"], "category": question["category"], "query": question["query"],
           "answerable": question["answerable"], "gold_ids": sorted(question["gold_ids"]),
           "top5": top5, "scores": [{"id": s["id"], "score": s["score"]} for s in sources],
           "max_score": max((s["score"] for s in sources), default=None)}
    lang = _corpus_language(question)
    if lang is not None:
        row["corpus_language"] = lang
    return row


def _markdown(report):
    meta, counts = report["provenance"], report["category_counts"]
    proto = report.get("protocol") or {"dense_and_sparse_depth": 50, "distinct_fused_depth": 12}
    lines = ["# 运维知识库离线消融评测", "",
             f"{meta['documents']} 篇文档，{meta['chunks']} 个切片。术语题 {counts['exact']} 道，"
             f"语义改写题 {counts['semantic']} 道，库外题 {counts['out_of_scope']} 道。",
             "", f"检索按题宏平均，二元相关性由冻结的标注切片决定。稠密和稀疏各取最多 {proto['dense_and_sparse_depth']} 条，"
             f"融合去重后最多 {proto['distinct_fused_depth']} 条进入重排。各方法评估前五条，阈值包含等号。", ""]
    for name, title in (("all", "全部可答题"), ("exact", "精确术语"), ("semantic", "语义改写")):
        lines += [f"## {title}", "", "| 方法 | Hit@1 | Hit@5 | Recall@5 | MRR@5 | NDCG@5 |",
                  "| --- | ---: | ---: | ---: | ---: | ---: |"]
        for key, label in METHODS.items():
            metrics = report["retrieval"][name][key]
            lines.append("| " + label + " | " + " | ".join(f"{metrics[m]:.4f}" for m in RANK_METRICS) + " |")
        lines.append("")
    by_lang = report.get("by_corpus_language") or {}
    if by_lang:
        lines += ["## 按文档语言分层（中文单语模型 bge-small-zh-v1.5 能力边界）", ""]
        for lang, title in (("zh", "中文文档（同语言检索）"), ("en", "英文文档（跨语言检索）")):
            if lang not in by_lang:
                continue
            lines += [f"### {title}（{by_lang[lang]['count']} 题）", "",
                      "| 方法 | Hit@1 | Hit@5 | Recall@5 | MRR@5 | NDCG@5 |",
                      "| --- | ---: | ---: | ---: | ---: | ---: |"]
            for key, label in METHODS.items():
                metrics = by_lang[lang]["retrieval"][key]
                lines.append("| " + label + " | " + " | ".join(f"{metrics[m]:.4f}" for m in RANK_METRICS) + " |")
            lines.append("")
    lines += ["## 首轮阈值门控", "", "F1 正类为应拒答的库外问题。仅当所有候选都低于阈值时计为拒答，"
              "本表衡量首轮是否应返回来源。", "",
              "| 阈值 | 库外正确拒答数 | 库外拒答率 | 库内误拒数 | 库内误拒率 | 准确率 | 拒答 F1 |",
              "| ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for s in report["threshold_scan"]:
        lines.append(f"| {s['threshold']:.1f} | {s['correct_rejects']} | {s['rejection_recall']:.2%} | "
                     f"{s['false_refusals']} | {s['false_refusal_rate']:.2%} | {s['accuracy']:.2%} | "
                     f"{s['f1_rejection']:.4f} |")
    lines += ["", f"本集平衡准确率最高的阈值为 {report['descriptive_best_threshold']:.1f}，"
              "并列时优先较低误拒率。生产默认值为 0.5。", "", "## SSE 确定性回放", "",
              f"{report['grounding']['case_count']} 条回放使用固定模型输出，运行实际 SSE 发布和引用核验代码。",
              "", "| 指标 | 通过 / 总数 | 比率 |", "| --- | ---: | ---: |"]
    labels = {"invalid_citation_block_rate": "非法引用拦截", "valid_citation_retention_rate": "合法引用保留",
              "empty_evidence_refusal_rate": "无证据显式拒答"}
    for key, label in labels.items():
        metric = report["grounding"]["metrics"][key]
        lines.append(f"| {label} | {metric['passed']} / {metric['total']} | {metric['rate']:.2%} |")
    lines += ["", "在同一批含证据的草稿上逐层比较是否发布。", "",
              "| 发布规则 | 非法引用拦截 | 合法引用保留 |", "| --- | ---: | ---: |"]
    stages = {"draft_only": "直接发布草稿", "syntax_only": "仅检查引用格式与编号",
              "verified_sse": "格式检查 + 核验后发布 SSE"}
    for stage, label in stages.items():
        scores = report["grounding"]["citation_ablation"][stage]
        cells = [f"{s['passed']}/{s['total']}（{s['rate']:.2%}）" for s in
                 (scores["invalid_citation_block_rate"], scores["valid_citation_retention_rate"])]
        lines.append("| " + " | ".join([label, *cells]) + " |")
    failed = [case for case in report["grounding"]["cases"] if not case["passed"]]
    if failed:
        lines += ["", "与期望不符的回放如下。", ""]
        for case in failed:
            lines.append(f"- {case['id']} · {case['note']}（期望 {case['expected']}，实际 {case['observed']}）。")
    lines += ["", "回放为写作和核验环节注入固定输出，实测确定性发布规则。"
              "逐题 Top-5、重排分数、回放明细、模型与语料指纹见同目录 JSON。", ""]
    return "\n".join(lines)


def _write(path, content):
    with NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as out:
        tmp = Path(out.name)
        try:
            out.write(content)
        except BaseException:
            out.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def evaluate(questions_path, root, workers=1):
    from evals.rag_gold import validate_questions
    from evals.rag_grounding_replay import replay_grounding

    folder = _generation(root)
    questions = validate_questions(questions_path, root)
    meta = provenance(folder, questions_path)
    rows = []
    for number, (question, result) in enumerate(zip(questions, retrieve(questions, root, workers), strict=True), 1):
        if result["generation"] != folder.name:
            raise ValueError("Evaluation index changed during run")
        rows.append(result_row(question, result))
        print(f"[{number}/{len(questions)}] {question['id']}", file=sys.stderr, flush=True)
    if folder != _generation(root):
        raise ValueError("Evaluation index changed during run")
    retrieval, scan, best = summarize(rows)
    dw, sw = hybrid_search.configured_rrf_weights()
    cand_limit = hybrid_search.configured_candidate_limit()
    return dict(provenance=meta, category_counts=dict(Counter(r["category"] for r in rows)),
                protocol={"top_k": 5, "rrf_weights": [dw, sw], "rrf_k": hybrid_search.DEFAULT_RRF_K,
                          "dense_and_sparse_depth": hybrid_search.DEFAULT_RECALL_DEPTH,
                          "distinct_fused_depth": cand_limit, "default_threshold": DEFAULT_GATE,
                          "positive_class_for_gate_f1": "unanswerable", "relevance": "binary chunk IDs",
                          "query_rewriting": False, "recovery": False, "aggregation": "question macro"},
                retrieval=retrieval, by_corpus_language=summarize_by_language(rows),
                threshold_scan=scan, descriptive_best_threshold=best,
                grounding=replay_grounding(), cases=rows)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--index", type=Path, default=EVAL_ROOT / "index")
    parser.add_argument("--questions", type=Path, default=QUESTIONS)
    parser.add_argument("--output-dir", type=Path, default=EVAL_ROOT)
    parser.add_argument("--workers", type=int, choices=range(1, 9), default=1)
    args = parser.parse_args(argv)
    output = args.output_dir.resolve()
    if output == DEFAULT_INDEX.resolve() or DEFAULT_INDEX.resolve() in output.parents:
        parser.error("Reports must be outside the production index")
    os.environ["ANONYMIZED_TELEMETRY"] = "False"
    report = evaluate(args.questions, args.index.resolve(), args.workers)
    rendered = _markdown(report)
    output.mkdir(parents=True, exist_ok=True)
    _write(output / "rag_eval_report.json", json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
    _write(output / "rag_eval_report.md", rendered)
    print(rendered)


if __name__ == "__main__":
    main()
