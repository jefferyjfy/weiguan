"""Shared index location, lexical token format, Milvus vector store and local fallback."""
from functools import lru_cache
import json
import logging
import os
from pathlib import Path
import re

from guanwei.config import PROJECT_ROOT

ROOT = PROJECT_ROOT / ".cache" / "knowledge"
LOGGER = logging.getLogger(__name__)


def terms(text):
    import jieba
    # Hex encoding keeps punctuation in identifiers such as DB-01 intact in FTS5.
    for part in re.findall(r"[a-z0-9]+(?:[-_.][a-z0-9]+)*|[\u3400-\u9fff]+", text.lower()):
        if part.isascii():
            yield part.encode().hex()
            if any(sep in part for sep in ("-", "_", ".")):
                for sub in re.split(r"[-_.]+", part):
                    if len(sub) >= 2 and sub != part:
                        yield sub.encode().hex()
        else:
            for term in jieba.cut_for_search(part):
                yield term.encode().hex()


@lru_cache(maxsize=2)
def client(folder):
    import chromadb
    path = str((Path(folder) / "vectors").resolve())
    # The native HNSW loader in Chroma 1.5.9 on Windows cannot reopen a
    # persisted graph through a non-ASCII absolute path. The same files load
    # through an ASCII relative path when launched from the project directory.
    if os.name == "nt" and not path.isascii():
        try:
            relative = os.path.relpath(path)
        except ValueError:  # The working directory can be on another drive.
            relative = path
        if relative.isascii():
            path = relative
    return chromadb.PersistentClient(path=path)


def milvus_configured() -> bool:
    return bool(os.getenv("MILVUS_URI", "").strip())


def milvus_strict() -> bool:
    return os.getenv("MILVUS_STRICT", "").strip().lower() in {"1", "true", "yes"}


def open_vector_store(folder: Path, *, fallback_client_fn=None):
    """Return a connected MilvusVectorStore when MILVUS_URI is reachable, else local store."""
    folder = Path(folder)
    local_fn = fallback_client_fn or client
    uri = os.getenv("MILVUS_URI", "").strip()
    if not uri:
        return local_fn(folder), "local_persistent"

    from guanwei.storage.milvus_store import MilvusStoreError, MilvusVectorStore

    try:
        store = MilvusVectorStore.from_env(generation=folder.name)
        if store is not None:
            store.check_connection()
            return store, "milvus"
    except Exception as exc:
        if milvus_strict():
            if isinstance(exc, MilvusStoreError):
                raise
            raise MilvusStoreError(f"Strict Milvus connection failed for {uri}: {exc}") from exc
        LOGGER.warning(
            "Milvus endpoint %s unavailable (%s); falling back to local persistent vector engine.",
            uri,
            type(exc).__name__,
        )
    return local_fn(folder), "local_persistent"


def open_read_collection(folder: Path, name: str = "documents", *, fallback_client_fn=None):
    """Open the dense vector collection matching the generation's persisted backend."""
    folder = Path(folder)
    local_fn = fallback_client_fn or client
    meta_file = folder / "vector_backend.json"
    recorded_backend = None
    if meta_file.is_file():
        try:
            recorded_backend = json.loads(meta_file.read_text(encoding="utf-8")).get("backend")
        except Exception:
            recorded_backend = None

    if milvus_configured() and recorded_backend in ("milvus", None):
        store, backend = open_vector_store(folder, fallback_client_fn=local_fn)
        if backend == "milvus":
            col_name = store.resolve_collection_name(name)
            if store.client.has_collection(collection_name=col_name):
                return store.get_collection(name, embedding_function=None)
            if milvus_strict():
                from guanwei.storage.milvus_store import MilvusStoreError
                raise MilvusStoreError(f"Milvus collection '{col_name}' missing for generation {folder.name}")
            LOGGER.warning(
                "Milvus collection '%s' not found; falling back to local persistent vector index.",
                col_name,
            )

    return local_fn(folder).get_collection(name, embedding_function=None)
