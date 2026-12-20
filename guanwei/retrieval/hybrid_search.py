"""Online document retrieval, keyword-dominant weighted RRF fusion and ONNX reranking."""
from collections import defaultdict
from contextlib import closing
import os
from pathlib import Path
import sqlite3
from threading import RLock
import uuid

from guanwei.models.rag_models import ENCODER, encode, score
from guanwei.storage.knowledge_index import ROOT, client, open_read_collection, terms

LOCK = RLock()

# Benchmark B2 ablation optimum: keyword-dominant 0.2 Dense / 0.8 Sparse RRF
# with Top-12 Cross-Encoder candidate pool cuts CPU latency ~60% while keeping
# 94.6% out-of-scope gate accuracy at threshold 0.5.
DEFAULT_DENSE_WEIGHT = 0.2
DEFAULT_SPARSE_WEIGHT = 0.8
DEFAULT_RRF_K = 60
DEFAULT_RECALL_DEPTH = 50
DEFAULT_RERANK_CANDIDATES = 12
DEFAULT_RERANK_THRESHOLD = 0.5
DEFAULT_SATURATION_SCORE = 0.65
DEFAULT_STAGE1_PRIOR_WEIGHT = 0.14
DEFAULT_TOP_K = 5


def configured_rrf_weights(dense_weight=None, sparse_weight=None) -> tuple[float, float]:
    dw = (
        float(os.getenv("GUANWEI_RRF_DENSE_WEIGHT", str(DEFAULT_DENSE_WEIGHT)))
        if dense_weight is None
        else float(dense_weight)
    )
    sw = (
        float(os.getenv("GUANWEI_RRF_SPARSE_WEIGHT", str(DEFAULT_SPARSE_WEIGHT)))
        if sparse_weight is None
        else float(sparse_weight)
    )
    if dw < 0 or sw < 0 or (dw == 0 and sw == 0):
        raise ValueError("RRF weights must be non-negative with a positive sum")
    return dw, sw


def configured_candidate_limit(candidate_limit=None) -> int:
    limit = (
        int(os.getenv("GUANWEI_RERANK_CANDIDATES", str(DEFAULT_RERANK_CANDIDATES)))
        if candidate_limit is None
        else int(candidate_limit)
    )
    if limit < 1:
        raise ValueError("Rerank candidate pool limit must be positive")
    return limit


def fuse(dense, sparse, *, weights=None, k=DEFAULT_RRF_K):
    """Reciprocal Rank Fusion with per-list deduplication and optional list weights."""
    if k < 1:
        raise ValueError("RRF constant k must be positive")
    w_dense, w_sparse = (1.0, 1.0) if weights is None else weights
    if w_dense < 0 or w_sparse < 0 or (w_dense == 0 and w_sparse == 0):
        raise ValueError("RRF weights must be non-negative with a positive sum")
    scores = defaultdict(float)
    for weight, ids in ((w_dense, dense), (w_sparse, sparse)):
        if weight == 0:
            continue
        for rank, key in enumerate(dict.fromkeys(ids), 1):
            scores[key] += weight / (k + rank)
    return sorted(scores, key=lambda key: (-scores[key], key))


def hybrid_fuse(dense, sparse, *, dense_weight=None, sparse_weight=None, k=DEFAULT_RRF_K):
    """Weighted RRF defaulting to keyword-dominant 0.2 Dense / 0.8 Sparse."""
    dw, sw = configured_rrf_weights(dense_weight, sparse_weight)
    return fuse(dense, sparse, weights=(dw, sw), k=k)


def retrieve_candidates(
    query,
    root=ROOT,
    *,
    dense_weight=None,
    sparse_weight=None,
    candidate_limit=None,
    vector_store=None,
):
    """Return dense, sparse and RRF orders plus distinct candidate texts for BGE reranking."""
    root = Path(root)
    folder = root / uuid.UUID((root / "current").read_text().strip()).hex
    if (folder / "encoder").read_text().strip() != ENCODER:
        raise ValueError("Encoder changed. Rebuild the index.")
    dw, sw = configured_rrf_weights(dense_weight, sparse_weight)
    pool_limit = configured_candidate_limit(candidate_limit)
    uri = (folder / "terms.db").resolve().as_uri() + "?mode=ro"
    with LOCK, closing(sqlite3.connect(uri, uri=True)) as db:
        if vector_store is not None:
            if getattr(vector_store, "generation", None) is None:
                vector_store.generation = folder.name
            index = vector_store.get_collection("documents", embedding_function=None)
        else:
            index = open_read_collection(folder, "documents", fallback_client_fn=client)
        total_vectors = index.count()
        if total_vectors > 0:
            dense = index.query(
                query_embeddings=encode(["为这个句子生成表示以用于检索相关文章：" + query]),
                n_results=min(total_vectors, DEFAULT_RECALL_DEPTH),
                include=[],
            )["ids"][0]
        else:
            dense = []
        match = " OR ".join(dict.fromkeys(terms(query)))
        sparse = [
            r[0]
            for r in db.execute(
                "SELECT id FROM lexical WHERE lexical MATCH ? ORDER BY bm25(lexical), id LIMIT ?",
                (match, DEFAULT_RECALL_DEPTH),
            )
        ] if match else []
        candidates = {}
        for key in hybrid_fuse(dense, sparse, dense_weight=dw, sparse_weight=sw):
            row = db.execute("SELECT source,location,text FROM docs WHERE id=?", (key,)).fetchone()
            if row is None:
                continue
            source, loc, text = row
            candidates.setdefault(text, dict(id=key, source=source, location=loc, text=text))
            if len(candidates) == pool_limit:
                break
        return dict(
            query=query,
            generation=folder.name,
            dense=dense,
            sparse=sparse,
            fused=[d["id"] for d in candidates.values()],
            rrf_weights=[dw, sw],
            candidate_limit=pool_limit,
        ), list(candidates.values())


def rerank_candidates(query, documents, threshold):
    """Cross-encode fusion candidates once; gate on raw score and calibrate saturation ties with Stage-1 rank prior."""
    if not 0 <= threshold <= 1:
        raise ValueError("Invalid rerank threshold")
    scores = score(query, [d["text"] for d in documents]) if documents else []
    surviving = [
        (stage1_idx, dict(doc, score=float(s)))
        for stage1_idx, (doc, s) in enumerate(zip(documents, scores, strict=True))
        if threshold <= s <= 1
    ]

    def _calibrated_key(item):
        stage1_idx, doc = item
        raw = doc["score"]
        if raw >= DEFAULT_SATURATION_SCORE:
            prior = DEFAULT_STAGE1_PRIOR_WEIGHT / (1.0 + 0.6 * stage1_idx)
            return -(raw + prior)
        return -raw

    return [doc for _, doc in sorted(surviving, key=_calibrated_key)[:DEFAULT_TOP_K]]


def search(
    query,
    root=ROOT,
    *,
    threshold=None,
    dense_weight=None,
    sparse_weight=None,
    candidate_limit=None,
    vector_store=None,
):
    """Return the scored top five at the configured 0.5 threshold, or an explicit cutoff."""
    if threshold is None:
        threshold = float(os.getenv("GUANWEI_RAG_THRESHOLD", str(DEFAULT_RERANK_THRESHOLD)))
    extra = {}
    if dense_weight is not None:
        extra["dense_weight"] = dense_weight
    if sparse_weight is not None:
        extra["sparse_weight"] = sparse_weight
    if candidate_limit is not None:
        extra["candidate_limit"] = candidate_limit
    if vector_store is not None:
        extra["vector_store"] = vector_store
    with LOCK:
        result, documents = (
            retrieve_candidates(query, root, **extra)
            if extra
            else retrieve_candidates(query, root)
        )
        result["sources"] = rerank_candidates(query, documents, threshold)
        return result
