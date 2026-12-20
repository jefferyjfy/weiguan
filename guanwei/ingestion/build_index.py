"""Build paired lexical + Milvus/local dense indexes and atomically publish a new generation."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import uuid

from guanwei.ingestion.documents import chunks, sections
from guanwei.models.rag_models import ENCODER, encode
from guanwei.retrieval.source_router import (
    FORBIDDEN_VECTOR_CODE_EXTENSIONS,
    SUPPORTED_VECTOR_DOC_EXTENSIONS,
    validate_vector_ingest_source,
)
from guanwei.storage.knowledge_index import ROOT, client, milvus_configured, open_vector_store, terms


def build(
    source,
    root=ROOT,
    *,
    hnsw_settings=None,
    vector_write_batch=64,
    reject_code_files=True,
    vector_store=None,
):
    source = Path(source).resolve()
    if not source.is_dir():
        raise ValueError("Expected a document directory")
    if type(vector_write_batch) is not int or vector_write_batch < 1:
        raise ValueError("Expected a positive vector write batch size")
    folder = Path(root) / uuid.uuid4().hex
    folder.mkdir(parents=True)
    hnsw = {**(hnsw_settings or {}), "space": "cosine"}

    if vector_store is not None:
        store, backend = vector_store, getattr(vector_store, "backend_name", "custom")
        if backend == "milvus" and getattr(store, "generation", None) is None:
            store.generation = folder.name
    elif milvus_configured():
        store, backend = open_vector_store(folder, fallback_client_fn=client)
    else:
        store, backend = client(folder), "local_persistent"

    index = store.create_collection("documents", embedding_function=None,
                                    configuration={"hnsw": hnsw})
    count = 0
    with closing(sqlite3.connect(folder / "terms.db")) as db, db:
        db.execute("CREATE TABLE docs(id TEXT PRIMARY KEY, source TEXT, location TEXT, text TEXT)")
        db.execute("CREATE VIRTUAL TABLE lexical USING fts5(id UNINDEXED, terms)")
        for path in sorted(source.rglob("*")):
            if not path.is_file() or path.name.startswith("~$"):
                continue
            if not path.resolve().is_relative_to(source):
                continue
            suffix = path.suffix.lower()
            if reject_code_files and suffix in FORBIDDEN_VECTOR_CODE_EXTENSIONS:
                validate_vector_ingest_source(path)
            if suffix not in SUPPORTED_VECTOR_DOC_EXTENSIONS:
                continue
            validate_vector_ingest_source(path)
            name = path.relative_to(source).as_posix()
            before = count
            for location, text in sections(path):
                for number, piece in enumerate(chunks(text), 1):
                    key = str(count)
                    db.execute("INSERT INTO docs VALUES (?,?,?,?)",
                               (key, name, f"{location}·片段{number}", piece))
                    db.execute("INSERT INTO lexical VALUES (?,?)", (key, " ".join(terms(piece))))
                    count += 1
            if count == before:
                raise ValueError(f"No text extracted: {name}. Scans require OCR.")
        if not count:
            raise ValueError("No supported documents")
        cursor = db.execute("SELECT id,text,source,location FROM docs ORDER BY rowid")
        while batch := cursor.fetchmany(64):
            ids = [row[0] for row in batch]
            texts = [row[1] for row in batch]
            metadatas = [{"source": row[2], "location": row[3], "generation": folder.name} for row in batch]
            embeddings = encode(texts)
            for start in range(0, len(ids), vector_write_batch):
                stop = start + vector_write_batch
                if backend == "milvus":
                    index.add(
                        ids=ids[start:stop],
                        embeddings=embeddings[start:stop],
                        metadatas=metadatas[start:stop],
                    )
                else:
                    index.add(ids=ids[start:stop], embeddings=embeddings[start:stop])
        if index.count() != count:
            raise RuntimeError("Incomplete index")

    backend_meta = {"backend": backend, "generation": folder.name, "chunks": count}
    if backend == "milvus" and hasattr(store, "switch_generation_alias"):
        col_name = store.resolve_collection_name("documents")
        alias_info = store.switch_generation_alias(col_name)
        backend_meta["milvus"] = alias_info
    if backend == "milvus":
        (folder / "vector_backend.json").write_text(
            json.dumps(backend_meta, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    (folder / "encoder").write_text(ENCODER)
    pointer = folder / "pointer"
    pointer.write_text(folder.name)
    pointer.replace(Path(root) / "current")
    return count


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    print("Indexed chunks:", build(parser.parse_args().directory))
