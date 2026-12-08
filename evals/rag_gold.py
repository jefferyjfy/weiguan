"""Resolve human evidence annotations against a specific published RAG generation."""
import argparse
from collections import Counter, defaultdict
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import unicodedata
from uuid import UUID

from guanwei.config import PROJECT_ROOT


QUESTIONS = Path(__file__).with_name("rag_benchmark.json")
INDEX = PROJECT_ROOT / ".cache" / "rag_eval" / "index"
CATEGORIES = ("exact", "semantic", "out_of_scope")


def _normalize(value):
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def _strings(value):
    return isinstance(value, list) and bool(value) and all(
        isinstance(x, str) and x.strip() for x in value
    )


def _json_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Repeated key in RAG question JSON")
    return fields


def resolve_questions(questions, chunks):
    """Match quotes before checking location/digest, so a generic quote cannot pass by ID."""
    if not isinstance(questions, list) or not questions or not chunks:
        raise ValueError("A nonempty question set and corpus are required")
    by_source = defaultdict(list)
    for row in chunks:
        by_source[row["source"]].append(row)
    corpus_text = "\n".join(_normalize(row["text"]) for row in chunks)
    seen_ids, seen_queries, validated = set(), set(), []
    for q in questions:
        if not isinstance(q, dict):
            raise ValueError("Expected a RAG question object")
        if any(not isinstance(q.get(k), str) or not q[k].strip()
               for k in ("id", "query", "category", "notes")):
            raise ValueError("Each question needs an ID, query, category and review notes")
        qid, query, category = q["id"], _normalize(q["query"]), q["category"]
        if qid in seen_ids or query in seen_queries:
            raise ValueError(f"{qid}: duplicate question ID or query")
        seen_ids.add(qid)
        seen_queries.add(query)
        if (category not in CATEGORIES or type(q.get("answerable")) is not bool
                or q["answerable"] != (category != "out_of_scope")):
            raise ValueError(f"{qid}: inconsistent category/answerable label")
        sources = q.get("gold_sources")
        if not isinstance(sources, list) or bool(sources) != q["answerable"]:
            raise ValueError(f"{qid}: inconsistent gold evidence")

        matched = []
        for anchor in sources:
            if not isinstance(anchor, dict) or not _strings([anchor.get(k) for k in
                    ("source", "location", "quote", "sha256")]):
                raise ValueError(f"{qid}: incomplete source annotation")
            quote = anchor["quote"]
            if len(quote.strip()) < 12:
                raise ValueError(f"{qid}: quote too short for a unique evidence assertion")
            rows = [r for r in by_source.get(anchor["source"], []) if quote in r["text"]]
            if len(rows) != 1:
                raise ValueError(f"{qid}: expected exactly one matching evidence chunk")
            row = rows[0]
            if (row["location"] != anchor["location"] or
                    sha256(row["text"].encode("utf-8")).hexdigest() != anchor["sha256"]):
                raise ValueError(f"{qid}: evidence changed since annotation")
            if row["id"] in matched:
                raise ValueError(f"{qid}: duplicate evidence chunk")
            matched.append(row["id"])
        if not q["answerable"]:
            absent, near = q.get("absent_terms"), q.get("near_terms")
            if not _strings(absent) or not _strings(near):
                raise ValueError(f"{qid}: missing exclusion or near-domain assertions")
            absent = [_normalize(term) for term in absent]
            if not any(term in query for term in absent) or any(term in corpus_text for term in absent):
                raise ValueError(f"{qid}: missing-entity assertion does not hold")
            if any(_normalize(term) not in corpus_text for term in near):
                raise ValueError(f"{qid}: neighboring topic is absent from the corpus")
        validated.append(dict(q, gold_ids=matched))
    return validated


def validate_questions(path=QUESTIONS, index_root=INDEX):
    """Only read the real index. No encoder, network, or writable database connection."""
    questions = json.loads(Path(path).read_text(encoding="utf-8-sig"), object_pairs_hook=_json_fields)
    root = Path(index_root)
    generation = UUID((root / "current").read_text(encoding="utf-8").strip()).hex
    uri = (root / generation / "terms.db").resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        rows = list(db.execute("SELECT id,source,location,text FROM docs ORDER BY id"))
    return resolve_questions(questions, rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--questions", type=Path, default=QUESTIONS)
    parser.add_argument("--index", type=Path, default=INDEX)
    args = parser.parse_args()
    questions = validate_questions(args.questions, args.index)
    print(json.dumps(Counter(q["category"] for q in questions), sort_keys=True))
