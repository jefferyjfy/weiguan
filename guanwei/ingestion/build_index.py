"""Build paired indexes and atomically publish a new generation."""
import argparse
import sqlite3
import uuid
from contextlib import closing
from pathlib import Path

from guanwei.ingestion.documents import chunks, sections
from guanwei.models.rag_models import ENCODER, encode
from guanwei.storage.knowledge_index import ROOT, client, terms


def build(source, root=ROOT, *, hnsw_settings=None, vector_write_batch=64):
    source = Path(source).resolve()
    if not source.is_dir():
        raise ValueError("Expected a document directory")
    if type(vector_write_batch) is not int or vector_write_batch < 1:
        raise ValueError("Expected a positive vector write batch size")
    folder = root / uuid.uuid4().hex
    folder.mkdir(parents=True)
    hnsw = {**(hnsw_settings or {}), "space": "cosine"}
    index = client(folder).create_collection("documents", embedding_function=None,
                                             configuration={"hnsw": hnsw})
    count = 0
    with closing(sqlite3.connect(folder / "terms.db")) as db, db:
        db.execute("CREATE TABLE docs(id TEXT PRIMARY KEY, source TEXT, location TEXT, text TEXT)")
        db.execute("CREATE VIRTUAL TABLE lexical USING fts5(id UNINDEXED, terms)")
        for path in sorted(source.rglob("*")):
            if not path.is_file() or path.suffix.lower() not in {".md", ".markdown", ".pdf", ".docx"}:
                continue
            if not path.resolve().is_relative_to(source) or path.name.startswith("~$"):
                continue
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
        cursor = db.execute("SELECT id,text FROM docs ORDER BY rowid")
        while batch := cursor.fetchmany(64):
            ids, texts = zip(*batch)
            embeddings = encode(list(texts))
            for start in range(0, len(ids), vector_write_batch):
                stop = start + vector_write_batch
                index.add(ids=list(ids[start:stop]), embeddings=embeddings[start:stop])
        if index.count() != count:
            raise RuntimeError("Incomplete index")
    (folder / "encoder").write_text(ENCODER)
    pointer = folder / "pointer"
    pointer.write_text(folder.name)
    pointer.replace(root / "current")
    return count


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    print("Indexed chunks:", build(parser.parse_args().directory))
