import os
from unittest.mock import Mock

import pytest

from evals import build_rag_index
from guanwei.ingestion import build_index
from guanwei.storage import knowledge_index


@pytest.mark.skipif(os.name != "nt", reason="Windows native HNSW path handling")
def test_chroma_can_open_a_graph_below_a_unicode_working_directory(tmp_path, monkeypatch):
    chromadb = pytest.importorskip("chromadb")
    project = tmp_path / "研发项目"
    project.mkdir()
    monkeypatch.chdir(project)
    folder = project / "eval" / "index"
    captured = Mock()
    monkeypatch.setattr(chromadb, "PersistentClient", captured)
    knowledge_index.client(folder)
    path = captured.call_args.kwargs["path"]
    assert path.isascii() and (project / path).resolve() == folder / "vectors"


def test_manifest_distinguishes_headings_and_repeated_bodies(tmp_path):
    (tmp_path / "a.md").write_text("# Parent\n## A\nInspect server logs.\n## B\nInspect server logs.", encoding="utf-8")
    stats = build_rag_index.inspect_corpus(tmp_path)
    assert (stats["documents"], stats["chunks"], stats["unique_body_chunks"]) == (1, 3, 1)
    assert (stats["empty_body_chunks"], stats["duplicate_body_chunks"]) == (1, 1)


def test_refuses_service_index_before_creating_a_generation(tmp_path, monkeypatch):
    monkeypatch.setattr(build_rag_index, "SERVICE_INDEX", tmp_path / "index")
    with pytest.raises(ValueError, match="isolated"):
        build_rag_index.build_isolated(tmp_path)
    assert not (tmp_path / "index").exists()


@pytest.mark.parametrize(("settings", "write_batch", "expected_ids"), [
    (None, 64, [["0", "1", "2"]]),
    (build_rag_index.EVAL_HNSW, 1, [["0"], ["1"], ["2"]]),
])
def test_vector_write_order_and_encoder_batch_are_independent(tmp_path, monkeypatch, settings, write_batch, expected_ids):
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    (corpus / "notes.md").write_text("# a\nalpha\n# b\nbeta\n# c\ngamma", encoding="utf-8")
    client = Mock()
    collection = client.create_collection.return_value
    collection.count.return_value = 3
    encoder = Mock(return_value=[[1.0], [2.0], [3.0]])
    monkeypatch.setattr(build_index, "encode", encoder)
    monkeypatch.setattr(build_index, "terms", lambda text: ["term"])
    monkeypatch.setattr(build_index, "client", lambda folder: client)
    build_index.build(corpus, tmp_path / "index", hnsw_settings=settings, vector_write_batch=write_batch)
    encoder.assert_called_once()
    assert [call.kwargs["ids"] for call in collection.add.call_args_list] == expected_ids
    assert [vector for call in collection.add.call_args_list for vector in call.kwargs["embeddings"]] == encoder.return_value
    assert client.create_collection.call_args.kwargs["configuration"]["hnsw"] == {**(settings or {}), "space": "cosine"}
