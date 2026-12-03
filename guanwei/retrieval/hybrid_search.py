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


def search(query, root=ROOT):
    folder = root / uuid.UUID((root / "current").read_text()).hex
    if (folder / "encoder").read_text() != ENCODER:
        raise ValueError("Encoder changed. Rebuild the index.")
    with LOCK, closing(sqlite3.connect(folder / "terms.db")) as db:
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
        threshold = float(os.getenv("GUANWEI_RAG_THRESHOLD", "0.5"))
        if not 0 <= threshold <= 1:
            raise ValueError("Invalid rerank threshold")
        scores = score(query, list(candidates)) if candidates else []
        ranked = [dict(doc, score=float(s)) for doc, s in zip(candidates.values(), scores, strict=True)
                  if threshold <= s <= 1]
        sources = sorted(ranked, key=lambda d: -d["score"])[:5]
        return dict(query=query, generation=folder.name, dense=dense, sparse=sparse,
                    fused=[d["id"] for d in candidates.values()], sources=sources)
