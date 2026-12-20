"""Production Milvus vector store backed by pymilvus with atomic alias switching."""
from __future__ import annotations

import logging
import os
import re
from typing import Any

from pymilvus import DataType, MilvusClient, MilvusException, connections

LOGGER = logging.getLogger(__name__)

DEFAULT_VECTOR_DIM = 512
DEFAULT_COLLECTION_PREFIX = "guanwei_docs"
DEFAULT_METRIC_TYPE = "COSINE"
DEFAULT_INDEX_TYPE = "HNSW"
DEFAULT_HNSW_M = 16
DEFAULT_HNSW_EF_CONSTRUCTION = 200
DEFAULT_SEARCH_EF = 64


class MilvusStoreError(RuntimeError):
    """Raised when a strict Milvus operation or connection fails."""


def sanitize_collection_name(name: str, prefix: str = DEFAULT_COLLECTION_PREFIX) -> str:
    """Ensure a valid Milvus identifier ([A-Za-z_][A-Za-z0-9_]*, <= 255 chars)."""
    cleaned = re.sub(r"[^A-Za-z0-9_]", "_", (name or "").strip()).strip("_")
    if not cleaned:
        cleaned = "default"
    full = f"{prefix}_{cleaned}" if prefix and not cleaned.startswith(prefix) else cleaned
    if not (full[0].isalpha() or full[0] == "_"):
        full = f"c_{full}"
    return full[:255]


class MilvusCollectionAdapter:
    """Collection handle adapting MilvusVectorStore to the index builder/retriever contract."""

    def __init__(
        self,
        store: MilvusVectorStore,
        collection_name: str,
        *,
        dim: int | None = None,
        index_type: str = DEFAULT_INDEX_TYPE,
        metric_type: str = DEFAULT_METRIC_TYPE,
        hnsw_m: int = DEFAULT_HNSW_M,
        ef_construction: int = DEFAULT_HNSW_EF_CONSTRUCTION,
        create_if_ready: bool = False,
    ) -> None:
        self.store = store
        self.collection_name = collection_name
        self._dim = dim
        self._index_type = index_type.upper()
        self._metric_type = metric_type.upper()
        self._hnsw_m = int(hnsw_m)
        self._ef_construction = int(ef_construction)
        if create_if_ready and dim is not None:
            self.store.ensure_collection(
                self.collection_name,
                dim=dim,
                metric_type=self._metric_type,
                index_type=self._index_type,
                hnsw_m=self._hnsw_m,
                ef_construction=self._ef_construction,
            )

    def add(
        self,
        *,
        ids: list[str],
        embeddings: list[list[float]],
        metadatas: list[dict[str, Any]] | None = None,
    ) -> int:
        if not ids:
            return 0
        if len(ids) != len(embeddings):
            raise ValueError("ids and embeddings length mismatch")
        dim = self._dim or len(embeddings[0])
        self._dim = dim
        self.store.ensure_collection(
            self.collection_name,
            dim=dim,
            metric_type=self._metric_type,
            index_type=self._index_type,
            hnsw_m=self._hnsw_m,
            ef_construction=self._ef_construction,
        )
        return self.store.upsert_batch(
            self.collection_name,
            ids=ids,
            embeddings=embeddings,
            metadatas=metadatas,
            batch_size=max(1, len(ids)),
        )

    def query(
        self,
        *,
        query_embeddings: list[list[float]],
        n_results: int = 50,
        include: list[str] | None = None,
        filter_expr: str = "",
    ) -> dict[str, Any]:
        if n_results <= 0 or not query_embeddings:
            return {"ids": [[] for _ in query_embeddings], "distances": [[] for _ in query_embeddings]}
        hits_per_query = self.store.search_vectors(
            self.collection_name,
            query_embeddings=query_embeddings,
            top_k=n_results,
            metric_type=self._metric_type,
            filter_expr=filter_expr,
        )
        ids = [[hit["id"] for hit in hits] for hits in hits_per_query]
        # Convert COSINE similarity s in [-1, 1] to distance (1 - s) so callers expecting
        # distance semantics see smaller = closer while preserving exact rank order.
        distances = [[max(0.0, 1.0 - float(hit["score"])) for hit in hits] for hits in hits_per_query]
        payload: dict[str, Any] = {"ids": ids}
        if include is None or "distances" in include:
            payload["distances"] = distances
        return payload

    def count(self) -> int:
        return self.store.count(self.collection_name)


class MilvusVectorStore:
    """Real pymilvus vector storage engine for ops runbooks and postmortem chunks."""

    backend_name = "milvus"

    def __init__(
        self,
        uri: str,
        *,
        token: str = "",
        db_name: str = "default",
        collection_prefix: str = DEFAULT_COLLECTION_PREFIX,
        generation: str | None = None,
        timeout: float = 3.0,
        milvus_client: Any | None = None,
        register_connection: bool = False,
    ) -> None:
        if not isinstance(uri, str) or not uri.strip():
            raise ValueError("MILVUS_URI must be a non-empty URI string.")
        self.uri = uri.strip()
        self.token = token.strip()
        self.db_name = (db_name or "default").strip()
        self.collection_prefix = collection_prefix.strip() or DEFAULT_COLLECTION_PREFIX
        self.generation = generation
        self.timeout = float(timeout)
        self._connection_alias: str | None = None

        if milvus_client is not None:
            self._client = milvus_client
        else:
            kwargs: dict[str, Any] = {"uri": self.uri, "timeout": self.timeout}
            if self.token:
                kwargs["token"] = self.token
            if self.db_name and not self.uri.endswith(".db"):
                kwargs["db_name"] = self.db_name
            try:
                self._client = MilvusClient(**kwargs)
                if register_connection and self.uri.startswith(("http://", "https://", "tcp://")):
                    alias = f"guanwei_{abs(hash((self.uri, self.db_name))) % 100000}"
                    connections.connect(
                        alias=alias,
                        uri=self.uri,
                        token=self.token or None,
                        timeout=self.timeout,
                    )
                    self._connection_alias = alias
            except Exception as exc:
                raise MilvusStoreError(f"Failed to connect to Milvus at {self.uri}: {exc}") from exc

    @classmethod
    def from_env(cls, *, generation: str | None = None) -> MilvusVectorStore | None:
        uri = os.getenv("MILVUS_URI", "").strip()
        if not uri:
            return None
        token = os.getenv("MILVUS_TOKEN", "").strip()
        db_name = os.getenv("MILVUS_DB_NAME", "default").strip() or "default"
        prefix = os.getenv("MILVUS_COLLECTION_PREFIX", DEFAULT_COLLECTION_PREFIX).strip()
        timeout = float(os.getenv("MILVUS_CONNECT_TIMEOUT", "2.5"))
        return cls(
            uri=uri,
            token=token,
            db_name=db_name,
            collection_prefix=prefix,
            generation=generation,
            timeout=timeout,
        )

    @property
    def client(self) -> Any:
        return self._client

    @property
    def current_alias(self) -> str:
        return f"{self.collection_prefix}_current"

    def resolve_collection_name(self, name: str = "documents", generation: str | None = None) -> str:
        gen = generation if generation is not None else self.generation
        if gen:
            return sanitize_collection_name(f"{name}_{gen}", prefix=self.collection_prefix)
        return sanitize_collection_name(name, prefix=self.collection_prefix)

    def check_connection(self) -> bool:
        try:
            self._client.list_collections()
            return True
        except Exception as exc:
            raise MilvusStoreError(f"Milvus health check failed for {self.uri}: {exc}") from exc

    @staticmethod
    def build_collection_schema(dim: int) -> Any:
        if type(dim) is not int or dim < 1:
            raise ValueError(f"Vector dimension must be a positive integer, got {dim!r}")
        schema = MilvusClient.create_schema(auto_id=False, enable_dynamic_field=True)
        schema.add_field(field_name="id", datatype=DataType.VARCHAR, is_primary=True, max_length=128)
        schema.add_field(field_name="vector", datatype=DataType.FLOAT_VECTOR, dim=dim)
        schema.add_field(field_name="source", datatype=DataType.VARCHAR, max_length=512)
        schema.add_field(field_name="location", datatype=DataType.VARCHAR, max_length=256)
        schema.add_field(field_name="generation", datatype=DataType.VARCHAR, max_length=64)
        return schema

    @staticmethod
    def build_index_params(
        *,
        index_type: str = DEFAULT_INDEX_TYPE,
        metric_type: str = DEFAULT_METRIC_TYPE,
        hnsw_m: int = DEFAULT_HNSW_M,
        ef_construction: int = DEFAULT_HNSW_EF_CONSTRUCTION,
    ) -> Any:
        normalized_index = (index_type or DEFAULT_INDEX_TYPE).upper()
        normalized_metric = (metric_type or DEFAULT_METRIC_TYPE).upper()
        index_params = MilvusClient.prepare_index_params()
        params: dict[str, Any] = {}
        if normalized_index == "HNSW":
            params = {"M": int(hnsw_m), "efConstruction": int(ef_construction)}
        elif normalized_index == "IVF_FLAT":
            params = {"nlist": 128}
        index_params.add_index(
            field_name="vector",
            index_type=normalized_index,
            metric_type=normalized_metric,
            index_name="idx_vector",
            params=params,
        )
        return index_params

    def ensure_collection(
        self,
        collection_name: str,
        dim: int = DEFAULT_VECTOR_DIM,
        *,
        metric_type: str = DEFAULT_METRIC_TYPE,
        index_type: str = DEFAULT_INDEX_TYPE,
        hnsw_m: int = DEFAULT_HNSW_M,
        ef_construction: int = DEFAULT_HNSW_EF_CONSTRUCTION,
    ) -> str:
        if self._client.has_collection(collection_name=collection_name):
            return collection_name

        schema = self.build_collection_schema(dim)
        try:
            index_params = self.build_index_params(
                index_type=index_type,
                metric_type=metric_type,
                hnsw_m=hnsw_m,
                ef_construction=ef_construction,
            )
            self._client.create_collection(
                collection_name=collection_name,
                schema=schema,
                index_params=index_params,
            )
        except MilvusException:
            if index_type.upper() == "AUTOINDEX":
                raise
            # Serverless / Lite profiles may only permit AUTOINDEX; degrade cleanly.
            fallback_params = self.build_index_params(
                index_type="AUTOINDEX",
                metric_type=metric_type,
            )
            self._client.create_collection(
                collection_name=collection_name,
                schema=schema,
                index_params=fallback_params,
            )

        if hasattr(self._client, "load_collection"):
            self._client.load_collection(collection_name=collection_name)
        return collection_name

    def upsert_batch(
        self,
        collection_name: str,
        ids: list[str],
        embeddings: list[list[float]],
        *,
        metadatas: list[dict[str, Any]] | None = None,
        batch_size: int = 64,
    ) -> int:
        if len(ids) != len(embeddings):
            raise ValueError("ids and embeddings must have identical length")
        if batch_size < 1:
            raise ValueError("batch_size must be positive")
        if not ids:
            return 0

        self.ensure_collection(collection_name, dim=len(embeddings[0]))
        written = 0
        gen = self.generation or ""
        for start in range(0, len(ids), batch_size):
            stop = start + batch_size
            rows = []
            for offset, (doc_id, vector) in enumerate(
                zip(ids[start:stop], embeddings[start:stop], strict=True), start=start
            ):
                meta = metadatas[offset] if metadatas and offset < len(metadatas) else {}
                rows.append({
                    "id": str(doc_id),
                    "vector": [float(v) for v in vector],
                    "source": str(meta.get("source", ""))[:512],
                    "location": str(meta.get("location", ""))[:256],
                    "generation": str(meta.get("generation", gen))[:64],
                })
            result = self._client.upsert(collection_name=collection_name, data=rows)
            if isinstance(result, dict) and "upsert_count" in result:
                written += int(result["upsert_count"])
            else:
                written += len(rows)

        if hasattr(self._client, "flush"):
            self._client.flush(collection_name=collection_name)
        if hasattr(self._client, "load_collection"):
            self._client.load_collection(collection_name=collection_name)
        return written

    def search_vectors(
        self,
        collection_name: str,
        query_embeddings: list[list[float]],
        *,
        top_k: int = 50,
        ef: int = DEFAULT_SEARCH_EF,
        metric_type: str = DEFAULT_METRIC_TYPE,
        filter_expr: str = "",
    ) -> list[list[dict[str, Any]]]:
        if not query_embeddings or top_k <= 0:
            return [[] for _ in query_embeddings]
        if not self._client.has_collection(collection_name=collection_name):
            return [[] for _ in query_embeddings]

        search_params = {
            "metric_type": (metric_type or DEFAULT_METRIC_TYPE).upper(),
            "params": {"ef": max(int(ef), int(top_k))},
        }
        kwargs: dict[str, Any] = {
            "collection_name": collection_name,
            "data": [[float(x) for x in vec] for vec in query_embeddings],
            "anns_field": "vector",
            "limit": int(top_k),
            "search_params": search_params,
            "output_fields": ["id", "source", "location"],
        }
        if filter_expr:
            kwargs["filter"] = filter_expr

        raw_results = self._client.search(**kwargs)
        parsed: list[list[dict[str, Any]]] = []
        for query_hits in raw_results:
            items: list[dict[str, Any]] = []
            for hit in query_hits:
                if isinstance(hit, dict):
                    entity = hit.get("entity") or {}
                    doc_id = hit.get("id", entity.get("id"))
                    score = hit.get("distance", hit.get("score", 0.0))
                    source = entity.get("source", hit.get("source", ""))
                    location = entity.get("location", hit.get("location", ""))
                else:
                    entity = getattr(hit, "entity", None) or {}
                    doc_id = getattr(hit, "id", None)
                    score = getattr(hit, "distance", getattr(hit, "score", 0.0))
                    source = entity.get("source", "") if isinstance(entity, dict) else ""
                    location = entity.get("location", "") if isinstance(entity, dict) else ""
                if doc_id is not None:
                    items.append({
                        "id": str(doc_id),
                        "score": float(score),
                        "source": source,
                        "location": location,
                    })
            parsed.append(items)
        return parsed

    def count(self, collection_name: str) -> int:
        if not self._client.has_collection(collection_name=collection_name):
            return 0
        if hasattr(self._client, "query"):
            try:
                rows = self._client.query(
                    collection_name=collection_name,
                    filter="",
                    output_fields=["count(*)"],
                )
                if rows and isinstance(rows[0], dict) and "count(*)" in rows[0]:
                    return int(rows[0]["count(*)"])
            except Exception:
                pass
        stats = self._client.get_collection_stats(collection_name=collection_name)
        return int(stats.get("row_count", 0))

    def switch_generation_alias(
        self,
        target_collection: str,
        *,
        alias_name: str | None = None,
        drop_previous: bool = False,
    ) -> dict[str, Any]:
        """Atomically rebind the active read alias to a newly published generation."""
        alias = alias_name or self.current_alias
        if not self._client.has_collection(collection_name=target_collection):
            raise MilvusStoreError(f"Target collection '{target_collection}' does not exist in Milvus.")

        previous: str | None = None
        try:
            info = self._client.describe_alias(alias=alias)
            if isinstance(info, dict):
                previous = info.get("collection_name") or None
        except Exception:
            previous = None

        if previous:
            self._client.alter_alias(collection_name=target_collection, alias=alias)
            action = "altered"
        else:
            try:
                self._client.create_alias(collection_name=target_collection, alias=alias)
                action = "created"
            except MilvusException:
                self._client.alter_alias(collection_name=target_collection, alias=alias)
                action = "altered"

        dropped = False
        if drop_previous and previous and previous != target_collection:
            self._client.drop_collection(collection_name=previous)
            dropped = True

        return {
            "alias": alias,
            "collection": target_collection,
            "previous_collection": previous,
            "action": action,
            "dropped_previous": dropped,
        }

    # --- Collection client protocol compatible with build_index & hybrid_search ---

    def create_collection(
        self,
        name: str = "documents",
        embedding_function: Any = None,
        configuration: dict[str, Any] | None = None,
        *,
        dim: int | None = None,
    ) -> MilvusCollectionAdapter:
        del embedding_function
        hnsw_cfg = (configuration or {}).get("hnsw") or {}
        space = str(hnsw_cfg.get("space", "cosine")).upper()
        metric = "COSINE" if space == "COSINE" else ("IP" if space == "IP" else "L2")
        index_type = str(hnsw_cfg.get("index_type", DEFAULT_INDEX_TYPE)).upper()
        hnsw_m = int(hnsw_cfg.get("M", DEFAULT_HNSW_M))
        ef_construction = int(hnsw_cfg.get("efConstruction", DEFAULT_HNSW_EF_CONSTRUCTION))
        col_name = self.resolve_collection_name(name)
        return MilvusCollectionAdapter(
            self,
            col_name,
            dim=dim,
            index_type=index_type,
            metric_type=metric,
            hnsw_m=hnsw_m,
            ef_construction=ef_construction,
            create_if_ready=dim is not None,
        )

    def get_collection(
        self,
        name: str = "documents",
        embedding_function: Any = None,
    ) -> MilvusCollectionAdapter:
        del embedding_function
        col_name = self.resolve_collection_name(name)
        return MilvusCollectionAdapter(self, col_name)

    def close(self) -> None:
        if self._connection_alias is not None:
            try:
                connections.disconnect(self._connection_alias)
            except Exception:
                pass
            self._connection_alias = None
        if hasattr(self._client, "close"):
            self._client.close()
