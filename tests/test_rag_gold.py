from hashlib import sha256

import pytest

from evals.rag_gold import resolve_questions


TEXT = "The pool releases the client connection at transaction end."
ROW = dict(id="7", source="pool.md", location="section 3 / #1", text=TEXT)
ANCHOR = dict(source=ROW["source"], location=ROW["location"], quote="at transaction end",
              sha256=sha256(TEXT.encode()).hexdigest())


def question(**fields):
    return dict({"id": "p", "query": "When is a connection released?", "category": "semantic",
                 "answerable": True, "gold_sources": [dict(ANCHOR)], "notes": "release boundary"}, **fields)


def test_exact_quotes_digest_and_multiple_valid_evidence():
    other = dict(ROW, id="11", source="clients.md")
    chosen = [ANCHOR, dict(ANCHOR, source=other["source"])]
    assert resolve_questions([question(gold_sources=chosen)], [ROW, other])[0]["gold_ids"] == ["7", "11"]
    with pytest.raises(ValueError, match="exactly one"):
        resolve_questions([question()], [ROW, dict(ROW, id="8", location="section 3 / #2")])
    with pytest.raises(ValueError, match="changed"):
        resolve_questions([question()], [dict(ROW, text=TEXT + " Another sentence.")])


def test_near_domain_exclusion_fails_after_missing_entity_enters_corpus():
    q = question(id="outside", query="Does Supavisor retain prepared state?",
                 category="out_of_scope", answerable=False, gold_sources=[],
                 absent_terms=["supavisor"], near_terms=["pool"])
    assert resolve_questions([q], [ROW])[0]["gold_ids"] == []
    with pytest.raises(ValueError, match="missing-entity"):
        resolve_questions([q], [dict(ROW, text=TEXT + " Supavisor is supported.")])
    with pytest.raises(ValueError, match="neighboring"):
        resolve_questions([dict(q, near_terms=["not-a-neighbour"])], [ROW])
    with pytest.raises(ValueError, match="missing-entity"):
        resolve_questions([dict(q, query="Another provider?")], [ROW])


def test_inconsistent_or_duplicate_questions_rejected():
    with pytest.raises(ValueError, match="inconsistent"):
        resolve_questions([question(answerable=False)], [ROW])
    with pytest.raises(ValueError, match="duplicate"):
        resolve_questions([question(), question(id="q2")], [ROW])
