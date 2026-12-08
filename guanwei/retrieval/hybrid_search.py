"""Online document retrieval, weighted rank fusion and reranking."""
import os
import sqlite3
import uuid
from collections import defaultdict
from contextlib import closing
from threading import RLock

from guanwei.models.rag_models import ENCODER, encode, score
from guanwei.storage.knowledge_index import ROOT, client, terms

LOCK = RLock()


def fuse(dense, sparse):
    scores = defaultdict(float)
    for weight, ids in ((0.6, dense), (0.4, sparse)):
        for rank, key in enumerate(dict.fromkeys(ids), 1):
            scores[key] += weight / (60 + rank)
    return sorted(scores, key=lambda k: (-scores[k], k))


def retrieve_candidates(query, root):
    """Return the three retrieval orders and the same distinct texts passed to BGE."""
    folder = root / uuid.UUID((root / "current").read_text()).hex
    if (folder / "encoder").read_text() != ENCODER:
        raise ValueError("Encoder changed. Rebuild the index.")
    uri = (folder / "terms.db").resolve().as_uri() + "?mode=ro"
    with LOCK, closing(sqlite3.connect(uri, uri=True)) as db:
        index = client(folder).get_collection("documents", embedding_function=None)
        dense = index.query(query_embeddings=encode(["为这个句子生成表示以用于检索相关文章：" + query]),
                            n_results=min(index.count(), 50), include=[])["ids"][0]
        match = " OR ".join(dict.fromkeys(terms(query)))
        sparse = [r[0] for r in db.execute(
            "SELECT id FROM lexical WHERE lexical MATCH ? ORDER BY bm25(lexical), id LIMIT 50",
            (match,))] if match else []
        candidates = {}
        for key in fuse(dense, sparse):
            source, loc, text = db.execute("SELECT source,location,text FROM docs WHERE id=?", (key,)).fetchone()
            candidates.setdefault(text, dict(id=key, source=source, location=loc, text=text))
            if len(candidates) == 30:
                break
        return dict(query=query, generation=folder.name, dense=dense, sparse=sparse,
                    fused=[d["id"] for d in candidates.values()]), list(candidates.values())


def rerank_candidates(query, documents, threshold):
    """Cross-encode fusion candidates once; ties retain their fusion order."""
    if not 0 <= threshold <= 1:
        raise ValueError("Invalid rerank threshold")
    scores = score(query, [d["text"] for d in documents]) if documents else []
    ranked = [dict(doc, score=float(s)) for doc, s in zip(documents, scores, strict=True)
              if threshold <= s <= 1]
    return sorted(ranked, key=lambda d: -d["score"])[:5]


def search(query, root=ROOT, *, threshold=None):
    """Return the scored top five at the configured threshold, or an explicit cutoff."""
    if threshold is None:
        threshold = float(os.getenv("GUANWEI_RAG_THRESHOLD", "0.5"))
    with LOCK:
        result, documents = retrieve_candidates(query, root)
        result["sources"] = rerank_candidates(query, documents, threshold)
        return result
