"""Contract and integration tests for MilvusVectorStore, hybrid RRF/Top-12 search, and runbooks."""
from __future__ import annotations

import math
from pathlib import Path
from unittest.mock import Mock

from pymilvus import DataType, MilvusException
import pytest

from guanwei.config import PROJECT_ROOT
from guanwei.ingestion import build_index, documents
from guanwei.retrieval import hybrid_search, runbooks
from guanwei.storage import knowledge_index
from guanwei.storage.milvus_store import (
    DEFAULT_VECTOR_DIM,
    MilvusStoreError,
    MilvusVectorStore,
    sanitize_collection_name,
)


class InMemoryMilvusClient:
    """Stateful in-process pymilvus.MilvusClient test double executing real cosine ANN math."""

    def __init__(self, *, reject_hnsw: bool = False) -> None:
        self.reject_hnsw = reject_hnsw
        self.collections: dict[str, dict] = {}
        self.aliases: dict[str, str] = {}
        self.loaded: set[str] = set()
        self.flushed: list[str] = []

    def list_collections(self) -> list[str]:
        return sorted(self.collections)

    def has_collection(self, collection_name: str) -> bool:
        target = self.aliases.get(collection_name, collection_name)
        return target in self.collections

    def create_collection(self, collection_name: str, schema=None, index_params=None, **kwargs) -> None:
        raw_items = list(index_params) if index_params is not None else []
        idx_list = [
            item.get_index_configs() if hasattr(item, "get_index_configs") else dict(item)
            for item in raw_items
        ]
        if self.reject_hnsw and any(cfg.get("index_type") == "HNSW" for cfg in idx_list):
            raise MilvusException(code=1, message="HNSW unsupported in Lite profile; use AUTOINDEX")
        self.collections[collection_name] = {
            "schema": schema,
            "index_params": idx_list,
            "rows": {},
        }

    def load_collection(self, collection_name: str) -> None:
        self.loaded.add(collection_name)

    def upsert(self, collection_name: str, data: list[dict]) -> dict:
        target = self.aliases.get(collection_name, collection_name)
        bucket = self.collections[target]["rows"]
        for row in data:
            bucket[str(row["id"])] = dict(row)
        return {"upsert_count": len(data)}

    def flush(self, collection_name: str) -> None:
        self.flushed.append(collection_name)

    def query(self, collection_name: str, filter: str = "", output_fields: list[str] | None = None) -> list[dict]:
        del filter
        target = self.aliases.get(collection_name, collection_name)
        rows = self.collections[target]["rows"]
        if output_fields == ["count(*)"]:
            return [{"count(*)": len(rows)}]
        return list(rows.values())

    def get_collection_stats(self, collection_name: str) -> dict:
        target = self.aliases.get(collection_name, collection_name)
        return {"row_count": len(self.collections[target]["rows"])}

    def search(
        self,
        collection_name: str,
        data: list[list[float]],
        anns_field: str = "vector",
        limit: int = 10,
        search_params: dict | None = None,
        output_fields: list[str] | None = None,
        **kwargs,
    ) -> list[list[dict]]:
        del anns_field, search_params, output_fields, kwargs
        target = self.aliases.get(collection_name, collection_name)
        rows = list(self.collections[target]["rows"].values())

        def cosine(a: list[float], b: list[float]) -> float:
            na = math.sqrt(sum(x * x for x in a)) or 1.0
            nb = math.sqrt(sum(y * y for y in b)) or 1.0
            return sum(x * y for x, y in zip(a, b, strict=True)) / (na * nb)

        all_hits = []
        for qvec in data:
            scored = sorted(
                rows,
                key=lambda row: (-cosine(qvec, row["vector"]), row["id"]),
            )[:limit]
            all_hits.append([
                {
                    "id": row["id"],
                    "distance": cosine(qvec, row["vector"]),
                    "entity": {
                        "id": row["id"],
                        "source": row.get("source", ""),
                        "location": row.get("location", ""),
                    },
                }
                for row in scored
            ])
        return all_hits

    def describe_alias(self, alias: str) -> dict:
        if alias not in self.aliases:
            raise MilvusException(code=1, message=f"alias {alias} not found")
        return {"alias": alias, "collection_name": self.aliases[alias]}

    def create_alias(self, collection_name: str, alias: str) -> None:
        if alias in self.aliases:
            raise MilvusException(code=1, message=f"alias {alias} already exists")
        self.aliases[alias] = collection_name

    def alter_alias(self, collection_name: str, alias: str) -> None:
        self.aliases[alias] = collection_name

    def drop_collection(self, collection_name: str) -> None:
        self.collections.pop(collection_name, None)


def _deterministic_vector(text: str) -> list[float]:
    lowered = text.lower()
    buckets = [
        ("postgres", "连接池", "deadlock", "死锁", "pool"),
        ("redis", "maxmemory", "缓存击穿", "bigkey"),
        ("502", "503", "upstream", "网关"),
        ("oomkilled", "137", "内存", "crashloopbackoff"),
    ]
    vec = [float(sum(tok in lowered for tok in group)) for group in buckets]
    norm = math.sqrt(sum(v * v for v in vec))
    return [v / norm for v in vec] if norm > 0 else [0.25, 0.25, 0.25, 0.25]


def test_pymilvus_schema_and_hnsw_autoindex_contracts():
    schema = MilvusVectorStore.build_collection_schema(DEFAULT_VECTOR_DIM)
    by_name = {field.name: field for field in schema.fields}
    assert set(by_name) >= {"id", "vector", "source", "location", "generation"}
    assert by_name["id"].is_primary is True
    assert by_name["id"].dtype == DataType.VARCHAR
    assert by_name["vector"].dtype == DataType.FLOAT_VECTOR
    assert by_name["vector"].params["dim"] == 512

    hnsw_params = list(MilvusVectorStore.build_index_params(
        index_type="HNSW", metric_type="COSINE", hnsw_m=16, ef_construction=200
    ))
    assert hnsw_params[0].field_name == "vector"
    hnsw_cfg = hnsw_params[0].get_index_configs()
    assert hnsw_cfg["index_type"] == "HNSW"
    assert hnsw_cfg["metric_type"] == "COSINE"
    assert hnsw_cfg["M"] == 16
    assert hnsw_cfg["efConstruction"] == 200

    auto_params = list(MilvusVectorStore.build_index_params(index_type="AUTOINDEX", metric_type="COSINE"))
    auto_cfg = auto_params[0].get_index_configs()
    assert auto_cfg["index_type"] == "AUTOINDEX"
    assert auto_cfg["metric_type"] == "COSINE"

    assert sanitize_collection_name("7569c9efb540", prefix="guanwei_docs") == "guanwei_docs_7569c9efb540"
    assert sanitize_collection_name("9abc", prefix="") == "c_9abc"


def test_milvus_hnsw_degrades_cleanly_to_autoindex_when_profile_requires():
    rpc = InMemoryMilvusClient(reject_hnsw=True)
    store = MilvusVectorStore("http://milvus:19530", milvus_client=rpc, generation="gen1")
    col = store.resolve_collection_name("documents")
    store.ensure_collection(col, dim=4, index_type="HNSW")
    assert rpc.collections[col]["index_params"][0]["index_type"] == "AUTOINDEX"


def test_end_to_end_milvus_build_hybrid_search_threshold_gate_and_alias_switch(tmp_path, monkeypatch):
    rpc = InMemoryMilvusClient()
    monkeypatch.setattr(build_index, "encode", lambda texts: [_deterministic_vector(t) for t in texts])
    monkeypatch.setattr(hybrid_search, "encode", lambda texts: [_deterministic_vector(t) for t in texts])

    def fake_rerank_score(query: str, texts: list[str]) -> list[float]:
        q_tokens = {"postgres", "连接池", "redis", "maxmemory", "502", "upstream"}
        active = {tok for tok in q_tokens if tok in query.lower()}
        if not active:
            return [0.12 for _ in texts]
        return [0.88 if any(tok in t.lower() for tok in active) else 0.18 for t in texts]

    monkeypatch.setattr(hybrid_search, "score", fake_rerank_score)

    corpus_v1 = tmp_path / "corpus_v1"
    corpus_v1.mkdir()
    (corpus_v1 / "pg.md").write_text(
        "# [DB-01] PostgreSQL 连接池耗尽\n核对同一请求的数据库连接耗时、连接池占用和等待数。",
        encoding="utf-8",
    )
    (corpus_v1 / "gw.md").write_text(
        "# [HTTP-01] 网关 502 故障\n遇到 502 upstream 按请求 ID 对齐网关与上游日志。",
        encoding="utf-8",
    )

    index_root = tmp_path / "knowledge_index"
    store_v1 = MilvusVectorStore("http://milvus:19530", milvus_client=rpc)
    chunks_v1 = build_index.build(corpus_v1, index_root, vector_store=store_v1, vector_write_batch=1)
    assert chunks_v1 == 2
    col_v1 = store_v1.resolve_collection_name("documents")
    assert rpc.aliases["guanwei_docs_current"] == col_v1
    assert store_v1.count(col_v1) == 2

    # In-scope hybrid retrieval hits Milvus + SQLite FTS5 BM25 + 0.2/0.8 RRF + Reranker >= 0.5
    hit = hybrid_search.search("PostgreSQL 连接池占用过高怎么查", root=index_root, vector_store=store_v1)
    assert hit["rrf_weights"] == [0.2, 0.8]
    assert hit["candidate_limit"] == 12
    assert len(hit["sources"]) == 1
    assert "连接池" in hit["sources"][0]["text"]
    assert hit["sources"][0]["score"] >= 0.5

    # Out-of-scope query scores < 0.5 and is rejected with empty sources
    rejected = hybrid_search.search("量子计算机室温超导材料怎么合成", root=index_root, vector_store=store_v1)
    assert rejected["sources"] == []

    # Second generation build switches Milvus alias atomically from col_v1 -> col_v2
    corpus_v2 = tmp_path / "corpus_v2"
    corpus_v2.mkdir()
    (corpus_v2 / "pg.md").write_text((corpus_v1 / "pg.md").read_text(encoding="utf-8"), encoding="utf-8")
    (corpus_v2 / "redis.md").write_text(
        "# [REDIS-01] Redis maxmemory 打满\n检查 INFO memory 与大 Key UNLINK 异步清理。",
        encoding="utf-8",
    )
    store_v2 = MilvusVectorStore("http://milvus:19530", milvus_client=rpc)
    chunks_v2 = build_index.build(corpus_v2, index_root, vector_store=store_v2)
    assert chunks_v2 == 2
    col_v2 = store_v2.resolve_collection_name("documents")
    assert col_v2 != col_v1
    assert rpc.aliases["guanwei_docs_current"] == col_v2

    redis_hit = hybrid_search.search("Redis maxmemory 打满报错", root=index_root, vector_store=store_v2)
    assert len(redis_hit["sources"]) == 1
    assert "REDIS-01" in redis_hit["sources"][0]["text"]


def test_offline_milvus_uri_falls_back_transparently_and_strict_mode_raises(tmp_path, monkeypatch):
    fallback_sentinel = Mock(name="local_persistent_client")
    monkeypatch.setenv("MILVUS_URI", "http://127.0.0.1:19539")
    monkeypatch.setenv("MILVUS_CONNECT_TIMEOUT", "0.15")
    monkeypatch.delenv("MILVUS_STRICT", raising=False)

    def broken_from_env(*, generation=None):
        raise MilvusStoreError(f"connection refused for {generation}")

    monkeypatch.setattr(MilvusVectorStore, "from_env", broken_from_env)
    store, backend = knowledge_index.open_vector_store(
        tmp_path / "gen_a", fallback_client_fn=lambda folder: fallback_sentinel
    )
    assert backend == "local_persistent"
    assert store is fallback_sentinel

    monkeypatch.setenv("MILVUS_STRICT", "1")
    with pytest.raises(MilvusStoreError):
        knowledge_index.open_vector_store(
            tmp_path / "gen_b", fallback_client_fn=lambda folder: fallback_sentinel
        )


def test_keyword_dominant_rrf_weights_and_top12_candidate_pool():
    assert hybrid_search.DEFAULT_DENSE_WEIGHT == 0.2
    assert hybrid_search.DEFAULT_SPARSE_WEIGHT == 0.8
    assert hybrid_search.DEFAULT_RERANK_CANDIDATES == 12

    # Unweighted generic RRF keeps rank-1 dense above rank-2 sparse;
    # 0.2/0.8 keyword-dominant RRF promotes rank-2 sparse ("c") above rank-1 dense ("a").
    assert hybrid_search.fuse(["a", "a", "b"], ["b", "c"]) == ["b", "a", "c"]
    assert hybrid_search.hybrid_fuse(["a", "a", "b"], ["b", "c"]) == ["b", "c", "a"]
    assert hybrid_search.hybrid_fuse(
        ["a", "b"], ["b", "c"], dense_weight=0.7, sparse_weight=0.3
    ) == ["b", "a", "c"]


def test_runbooks_has_zero_in_memory_sqlite_or_ephemeral_chroma_and_reuses_hybrid_search(tmp_path, monkeypatch):
    source_code = Path(runbooks.__file__).read_text(encoding="utf-8")
    assert ":memory:" not in source_code
    assert "EphemeralClient" not in source_code
    assert "diagnostic_cards_v1" not in source_code

    idx = tmp_path / "kb_index"
    idx.mkdir()
    (idx / "current").write_text("gen_test_01", encoding="utf-8")
    runbooks._cached_index_search.cache_clear()

    fake_search = Mock(return_value={
        "query": "Redis maxmemory OOM",
        "generation": "gen_test_01",
        "sparse": ["4"],
        "dense": ["4", "9"],
        "fused": ["4", "9"],
        "sources": [{
            "id": "4",
            "source": "03_redis_maxmemory_oom_and_bigkeys.md",
            "location": "第1节·片段1",
            "text": "# [REDIS-01] Redis 内存打满排障\n检查 INFO memory 淘汰策略并使用 UNLINK 异步释放大 Key。",
            "score": 0.91,
        }],
    })
    monkeypatch.setattr(hybrid_search, "search", fake_search)

    traced = runbooks.retrieve_with_trace("Redis maxmemory OOM", hybrid=True, root=idx)
    fake_search.assert_called_once()
    assert traced["retrieval"]["backend"] == "knowledge_index"
    assert traced["runbooks"][0]["id"] == "REDIS-01"
    assert "UNLINK" in traced["runbooks"][0]["guidance"]
    assert traced["retrieval"]["chroma_ids"] == ["REDIS-01"]

    # Static fallback when index directory is absent
    unindexed = runbooks.retrieve_with_trace("502 upstream gateway error", hybrid=False, root=tmp_path / "empty")
    assert unindexed["retrieval"]["backend"] == "static_fallback"
    assert unindexed["runbooks"][0]["id"] == "HTTP-01"


def test_expanded_knowledge_corpus_contains_at_least_16_authentic_runbooks():
    kb_dir = PROJECT_ROOT / "examples" / "knowledge"
    md_files = sorted(kb_dir.glob("*.md"))
    assert len(md_files) >= 16
    total_chunks = 0
    for md_path in md_files:
        sec_list = list(documents.sections(md_path))
        assert len(sec_list) >= 1, f"No sections extracted from {md_path.name}"
        for _, sec_text in sec_list:
            total_chunks += len(list(documents.chunks(sec_text)))
    assert total_chunks >= 35


@pytest.mark.skipif(
    not (
        (PROJECT_ROOT / ".cache" / "models" / "bge-small-zh-v1.5" / "tokenizer.json").is_file()
        and (PROJECT_ROOT / ".cache" / "models" / "bge-reranker-base" / "tokenizer.json").is_file()
        and (knowledge_index.ROOT / "current").is_file()
    ),
    reason="Requires local ONNX BGE models and built service knowledge index",
)
def test_real_onnx_hybrid_rag_recalls_runbook_and_gates_out_of_scope_queries():
    from guanwei.retrieval.source_router import SourceRouter

    router = SourceRouter()
    in_scope = router.retrieve("FastAPI 异步事件循环阻塞导致健康探针超时怎么排查")
    assert in_scope["source"] == "milvus_hybrid"
    sources = in_scope["data"]["sources"]
    assert len(sources) >= 1
    assert any("事件循环" in s["text"] or "ASYNC-01" in s["text"] for s in sources)
    assert all(s["score"] >= 0.5 for s in sources)

    out_of_scope = router.retrieve("如何烘焙法式羊角面包并控制黄油开酥发酵湿度")
    assert out_of_scope["source"] == "milvus_hybrid"
    assert out_of_scope["data"]["sources"] == []

