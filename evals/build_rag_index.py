"""Build the offline benchmark index from its own corpus with the production chunker."""
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
from tempfile import TemporaryDirectory
from uuid import UUID

from guanwei.config import PROJECT_ROOT
from guanwei.ingestion.build_index import build
from guanwei.ingestion.documents import chunks, sections
from guanwei.storage.knowledge_index import ROOT as SERVICE_INDEX


EVAL_DIR = PROJECT_ROOT / ".cache" / "rag_eval"
FORMATS = {".md", ".markdown", ".pdf", ".docx"}
MARKUP_ONLY = re.compile(r"^(?:#{1,6}(?:\s|$)|```|~~~)")
# Publish the final partial batch too. Otherwise a small corpus can fit entirely
# below Chroma's default sync threshold and reconstruct a different ANN graph on reopen.
EVAL_HNSW = {"num_threads": 1, "batch_size": 1, "sync_threshold": 1}


def _digest(rows):
    digest = hashlib.sha256()
    for row in rows:
        digest.update(json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()


def inspect_corpus(corpus):
    documents, rows = [], []
    body_texts = Counter()
    for path in sorted(corpus.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in FORMATS or path.name.startswith("~$"):
            continue
        if not path.resolve().is_relative_to(corpus.resolve()):
            raise ValueError("Corpus document points outside the benchmark corpus")
        source = path.relative_to(corpus).as_posix()
        documents.append((source, hashlib.sha256(path.read_bytes()).hexdigest()))
        for section, content in sections(path):
            for number, piece in enumerate(chunks(content), 1):
                rows.append((source, f"{section}·片段{number}", piece))
                # Ignore pure headings/fences when counting unique chunks with a body.
                body = " ".join(line.strip() for line in piece.splitlines()
                                if line.strip() and not MARKUP_ONLY.match(line.lstrip()))
                if body:
                    body_texts[" ".join(body.split())] += 1
    return {
        "documents": len(documents), "chunks": len(rows), "unique_body_chunks": len(body_texts),
        "empty_body_chunks": len(rows) - body_texts.total(),
        "duplicate_body_chunks": body_texts.total() - len(body_texts),
        "files_sha256": _digest(sorted(documents)), "chunks_sha256": _digest(rows),
    }


def build_isolated(base=EVAL_DIR):
    base = Path(base).resolve()
    corpus, root = (base / "corpus").resolve(), (base / "index").resolve()
    if (not root.is_relative_to(base) or not corpus.is_relative_to(base)
            or root.is_relative_to(SERVICE_INDEX.resolve()) or root.is_relative_to(corpus)
            or corpus.is_relative_to(root)):
        raise ValueError("Expected an isolated benchmark corpus and index")
    stats = inspect_corpus(corpus)
    if not 400 <= stats["unique_body_chunks"] <= stats["chunks"] <= 2500:
        raise ValueError(f"Expected 400–2500 benchmark chunks with at least 400 distinct bodies: {stats}")
    manifest = (base / "corpus_manifest.json").read_bytes()
    declared = json.loads(manifest)["documents"]
    if _digest(sorted((d["source"], d["sha256"]) for d in declared)) != stats["files_sha256"]:
        raise ValueError("Corpus files differ from the pinned source manifest")
    # Chroma can insert a multi-ID write in a different order across builds.
    # Preserve the encoder's batching but insert graph nodes in corpus order.
    # Small synchronized writes are expensive on mounted workspaces. Build on
    # local temp storage; exiting the child closes all SQLite and Chroma handles.
    with TemporaryDirectory(prefix="guanwei-rag-build-") as tmp:
        scratch = Path(tmp)
        with ProcessPoolExecutor(max_workers=1) as pool:
            count = pool.submit(build, corpus, root=scratch, hnsw_settings=EVAL_HNSW,
                                vector_write_batch=1).result()
        generation = UUID((scratch / "current").read_text(encoding="ascii")).hex
        folder = scratch / generation
        uri = (folder / "terms.db").as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            contents = db.execute("SELECT source,location,text FROM docs ORDER BY CAST(id AS INTEGER)")
            if count != stats["chunks"] or _digest(contents) != stats["chunks_sha256"]:
                raise ValueError("Index contents differ from the inspected corpus")
        if not any((folder / "vectors").glob("*/data_level0.bin")):
            raise ValueError("Benchmark HNSW graph has not been persisted")
        report = {**stats, "generation": generation, "hnsw_build_settings": EVAL_HNSW, "vector_write_batch": 1,
                  "corpus_manifest_sha256": hashlib.sha256(manifest).hexdigest()}
        (folder / "rag_eval_build.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        root.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=root, prefix=".publish-") as publishing:
            staging = Path(publishing)
            shutil.copytree(folder, staging / generation)
            (staging / generation).replace(root / generation)
            pointer = staging / "current"
            pointer.write_text(generation, encoding="ascii")
            pointer.replace(root / "current")
    return report


if __name__ == "__main__":
    os.environ["ANONYMIZED_TELEMETRY"] = "False"
    os.environ["RAYON_NUM_THREADS"] = "1"
    print(json.dumps(build_isolated(), ensure_ascii=False, indent=2))
