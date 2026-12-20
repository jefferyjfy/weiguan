"""Unit tests for the 3-way authoritative source router and code-ingestion gate."""
from pathlib import Path
from unittest.mock import Mock

import pytest

from guanwei.ingestion import build_index, documents
from guanwei.retrieval.source_router import (
    DataSource,
    SourceIngestionRejectedError,
    SourceRouter,
    classify_query,
    route_and_retrieve,
    validate_vector_ingest_source,
)


@pytest.mark.parametrize(
    "query",
    [
        "查询当前活跃故障单和排队任务的实时状态",
        "task_id=task_8821 当前任务进度和执行进度到哪一步了",
        "查看当前队列积压和告警发送状态 outbox 状态",
        "Show active incidents and running tasks in worker status",
    ],
)
def test_realtime_runtime_queries_route_to_postgresql(query):
    decision = classify_query(query)
    assert decision.source == DataSource.POSTGRESQL
    assert decision.source == "postgresql"
    assert decision.confidence >= 0.6
    assert decision.matched_signals


@pytest.mark.parametrize(
    "query, expected_file",
    [
        ("查看 guanwei/tasks/worker.py:42 附近的最新源码和最近提交", "guanwei/tasks/worker.py:42"),
        ("git diff commit a1b2c3d4 改了 src/handler.go 哪几行导致 panic", "src/handler.go"),
        ("谁修改了 app/router.ts#L18-25 的函数实现，查一下最近提交记录", "app/router.ts#L18-25"),
        ("Inspect recent commits and latest source code in core/engine.rs", "core/engine.rs"),
    ],
)
def test_code_and_diff_queries_route_to_local_git(query, expected_file):
    decision = classify_query(query)
    assert decision.source == DataSource.GIT
    assert decision.source == "git"
    assert expected_file in decision.metadata.get("file_refs", [])


@pytest.mark.parametrize(
    "query",
    [
        "PostgreSQL 连接池耗尽与 deadlock detected 怎么排查？",
        "GitHub Webhook 验签失败 401 排障手册与线上发布回滚 SOP",
        "Redis 内存打满 maxmemory OOM 与热点 Key 缓存击穿如何处理",
        "FastAPI 异步事件循环阻塞导致健康探针超时排查步骤",
        "Kubernetes 容器 OOMKilled Exit 137 与 CrashLoopBackOff 运维手册",
    ],
)
def test_runbook_and_postmortem_queries_route_to_milvus_hybrid_without_false_pg_or_git_trigger(query):
    decision = classify_query(query)
    assert decision.source == DataSource.MILVUS_HYBRID
    assert decision.source == "milvus_hybrid"


@pytest.mark.parametrize(
    "bad_filename",
    [
        "orchestrator.py",
        "OrderService.java",
        "main.go",
        "dashboard.ts",
        "bundle.js",
        "indexer.rs",
        "allocator.c",
        "tensor_op.cpp",
        ".git/config",
        "~$draft.docx",
    ],
)
def test_vector_ingest_gate_blocks_all_pure_source_code_files(tmp_path, bad_filename):
    target = tmp_path / bad_filename
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("def handler():\n    return 42\n", encoding="utf-8")

    with pytest.raises(SourceIngestionRejectedError):
        validate_vector_ingest_source(target)

    with pytest.raises(SourceIngestionRejectedError):
        list(documents.sections(target))


def test_build_index_rejects_mixed_directory_containing_source_code(tmp_path, monkeypatch):
    corpus = tmp_path / "mixed_corpus"
    corpus.mkdir()
    (corpus / "runbook.md").write_text("# [DB-01] 连接池排障\n检查活跃连接数。", encoding="utf-8")
    (corpus / "stale_service.py").write_text("def connect_db():\n    pass\n", encoding="utf-8")

    fake_client = Mock()
    fake_collection = fake_client.create_collection.return_value
    fake_collection.count.return_value = 1
    monkeypatch.setattr(build_index, "client", lambda folder: fake_client)
    monkeypatch.setattr(build_index, "encode", lambda texts: [[1.0, 0.0] for _ in texts])

    with pytest.raises(SourceIngestionRejectedError, match="blocked from vector ingestion"):
        build_index.build(corpus, tmp_path / "index")


def test_source_router_dispatches_exclusively_and_redacts_credentials():
    pg_cb = Mock(return_value={"active_incidents": 2, "dsn": "postgres://admin:superSecretPgPass@db:5432/app"})
    git_cb = Mock(side_effect= lambda q, dec: {"files": dec.metadata.get("file_refs", []), "diff": "+ timeout = 5"})
    rag_cb = Mock(return_value={"sources": [{"id": "0", "text": "核对连接池占用。[DB-01]"}]})

    router = SourceRouter(realtime_fn=pg_cb, git_fn=git_cb, knowledge_fn=rag_cb)

    pg_res = router.retrieve("查询 task_id=t100 的当前状态 password=inlineQuerySecret")
    assert pg_res["source"] == "postgresql"
    assert "superSecretPgPass" not in str(pg_res)
    assert "inlineQuerySecret" not in str(pg_res)
    assert pg_res["data"]["active_incidents"] == 2
    pg_cb.assert_called_once()
    git_cb.assert_not_called()
    rag_cb.assert_not_called()

    git_res = router.retrieve("查看 guanwei/agent/orchestrator.py:88 的最新源码与 git diff")
    assert git_res["source"] == "git"
    assert git_res["data"]["files"] == ["guanwei/agent/orchestrator.py:88"]
    git_cb.assert_called_once()
    rag_cb.assert_not_called()

    rag_res = route_and_retrieve(
        "PostgreSQL 死锁怎么排查",
        realtime_fn=pg_cb,
        git_fn=git_cb,
        knowledge_fn=rag_cb,
    )
    assert rag_res["source"] == "milvus_hybrid"
    assert rag_res["data"]["sources"][0]["id"] == "0"
    rag_cb.assert_called_once()


def test_explicit_source_override_and_validation():
    rag_cb = Mock(return_value={"sources": []})
    pg_cb = Mock(return_value={"status": "healthy"})
    router = SourceRouter(realtime_fn=pg_cb, knowledge_fn=rag_cb)

    forced = router.retrieve("general question", explicit_source="postgresql")
    assert forced["source"] == "postgresql"
    assert forced["route"]["signals"] == ["explicit_override"]
    pg_cb.assert_called_once()

    with pytest.raises(ValueError, match="Unknown data source"):
        router.retrieve("general question", explicit_source="elasticsearch")
