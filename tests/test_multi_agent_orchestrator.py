"""Unit tests for the LangGraph 3-way parallel multi-agent orchestrator."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from guanwei.agent.orchestrator import build_multi_agent_graph, run_agent, run_multi_agent


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        shell=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return proc.stdout.strip()


def _create_breaking_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "orders_repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.name", "Bob Engineer")
    _git(repo, "config", "user.email", "bob@example.com")

    target = repo / "src" / "orders" / "checkout.py"
    target.parent.mkdir(parents=True)
    target.write_text(
        "def finalize_order(payload: dict) -> str:\n"
        "    discount = payload.get('discount', 0)\n"
        "    amount = payload['amount'] - discount\n"
        "    return f'OK:{amount}'\n",
        encoding="utf-8",
    )
    _git(repo, "add", "src/orders/checkout.py")
    _git(repo, "commit", "-m", "feat(orders): baseline checkout")

    target.write_text(
        "def finalize_order(payload: dict) -> str:\n"
        "    discount = payload['promo']['rate']\n"
        "    amount = payload['amount'] * (1 - discount)\n"
        "    return f'OK:{amount}'\n",
        encoding="utf-8",
    )
    _git(repo, "add", "src/orders/checkout.py")
    _git(repo, "commit", "-m", "feat(orders): require promo.rate without None check")
    head_sha = _git(repo, "rev-parse", "HEAD")
    return repo, head_sha


def test_graph_structure_contains_all_five_langgraph_nodes():
    client = Mock()
    compiled = build_multi_agent_graph(client=client, model="stub-model")
    expected_nodes = {
        "denoise_and_route",
        "log_analysis_agent",
        "git_diff_agent",
        "knowledge_search_agent",
        "supervisor_summarize",
    }
    assert expected_nodes.issubset(set(compiled.nodes.keys()))


def test_end_to_end_parallel_three_subagents_with_git_diff_knowledge_and_on_step(tmp_path: Path):
    repo, head_sha = _create_breaking_repo(tmp_path)

    # Build a 2,500-line noisy service log ending in a Python KeyError stack trace
    spam_lines = [
        f"2026-12-20T08:00:{i % 60:02d}Z INFO [worker-{i % 4}] Heartbeat latency={10 + (i % 5)}ms"
        for i in range(2490)
    ]
    crash_lines = [
        "2026-12-20T08:05:11Z ERROR [checkout] Unhandled exception in POST /orders/submit",
        "Traceback (most recent call last):",
        '  File "/app/src/orders/checkout.py", line 2, in finalize_order',
        "    discount = payload['promo']['rate']",
        "KeyError: 'promo'",
    ]
    full_log = "\n".join([*spam_lines, *crash_lines])
    expected_keyerror_line = len(spam_lines) + 5

    # Mock client: Turn 1 (log_analysis_agent reads log window), Turn 2 (log_analysis_agent concludes),
    # Turn 3 (supervisor_summarize synthesizes log + git diff + knowledge runbook)
    window_call = SimpleNamespace(
        type="function_call",
        name="read_log_window",
        call_id="win-1",
        arguments=json.dumps({"center_line": expected_keyerror_line, "radius": 3}),
    )
    client = Mock()
    client.responses.create.side_effect = [
        SimpleNamespace(status="completed", output=[window_call], output_text="", model="m"),
        SimpleNamespace(
            status="completed",
            output=[],
            output_text=f"L{expected_keyerror_line} 抛出 KeyError: 'promo'。",
            model="m",
        ),
        SimpleNamespace(
            status="completed",
            output=[],
            output_text=(
                f"1. 故障根因：日志 L{expected_keyerror_line} 触发 KeyError: 'promo'；"
                f"2. 关联代码变更：提交 {head_sha[:8]} 修改了 src/orders/checkout.py:2 直接读取 payload['promo']；"
                "3. 修复建议：按手册 RB-KEY-01 使用 payload.get('promo') 做缺省容错并回滚问题提交。"
            ),
            model="m",
        ),
    ]

    kb_queries: list[str] = []

    def fake_knowledge_fn(query: str) -> dict:
        kb_queries.append(query)
        return {
            "matches": [
                {
                    "id": "RB-KEY-01",
                    "title": "促销字段缺省导致下单 KeyError 排障手册",
                    "action": "对可选 promo 字段改用 dict.get 并校验 schema 默认值。",
                }
            ]
        }

    recorded_steps: list[tuple[str, dict]] = []

    def on_step(step_name: str, payload: dict) -> None:
        recorded_steps.append((step_name, payload))

    result = run_agent(
        client,
        "m",
        "下单接口为什么报 500？最近哪次代码改动引起的？",
        full_log,
        repo_path=repo,
        commit_sha=head_sha,
        knowledge_fn=fake_knowledge_fn,
        on_step=on_step,
    )

    # Verify all 5 workflow steps executed and fired on_step in valid topological order
    step_names = [name for name, _ in recorded_steps]
    assert step_names[0] == "denoise_and_route"
    assert set(step_names[1:4]) == {
        "log_analysis_agent",
        "git_diff_agent",
        "knowledge_search_agent",
    }
    assert step_names[4] == "supervisor_summarize"

    # Verify log denoiser compression and candidate file extraction
    assert result["denoise_stats"]["filtered_line_ratio"] >= 0.99
    assert result["candidate_files"][0]["path"] == "/app/src/orders/checkout.py"
    assert result["candidate_files"][0]["source_line"] == 2

    # Verify git_diff_agent mapped /app/src/orders/checkout.py -> src/orders/checkout.py and found commit
    git_sub = result["subagents"]["git_diff"]
    assert git_sub["status"] == "inspected"
    assert git_sub["repo_bound"] is True
    assert git_sub["files_inspected"][0]["file_path"] == "src/orders/checkout.py"
    assert any(c["short_sha"] == head_sha[:8] for c in git_sub["suspected_commits"])

    # Verify knowledge_search_agent ran with extracted error keywords
    assert len(kb_queries) == 1
    assert "KeyError" in kb_queries[0]
    assert result["subagents"]["knowledge_search"]["matches"][0]["id"] == "RB-KEY-01"

    # Verify supervisor synthesis input actually received all 3 parallel reports
    supervisor_call_kwargs = client.responses.create.call_args_list[2].kwargs
    supervisor_payload = json.loads(supervisor_call_kwargs["input"][0]["content"])
    assert "KeyError" in supervisor_payload["log_analysis"]["findings"]
    assert (
        "require promo.rate without None check"
        in json.dumps(supervisor_payload["git_diff_analysis"], ensure_ascii=False)
    )
    assert supervisor_payload["knowledge_search"]["matches"][0]["id"] == "RB-KEY-01"

    # Verify combined tool_calls include both log window and git tools
    tool_names = [t["tool"] for t in result["tool_calls"]]
    assert "read_log_window" in tool_names
    assert "inspect_git_file_or_blame" in tool_names
    assert "inspect_git_recent_diff" in tool_names
    assert f"L{expected_keyerror_line}" in result["answer"]
    assert result["model_calls"] == 3


def test_graceful_fallback_without_local_git_repo_and_parallel_execution():
    log = "\n".join([
        "Traceback (most recent call last):",
        '  File "services/auth/token.py", line 57, in verify_jwt',
        "    raise ValueError('expired signature')",
        "ValueError: expired signature",
    ])

    thread_ids: set[int] = set()
    lock = threading.Lock()

    def slow_knowledge_fn(query: str) -> list[dict]:
        with lock:
            thread_ids.add(threading.get_ident())
        time.sleep(0.03)
        return [{"id": "AUTH-02", "content": "检查客户端时钟漂移与 refresh_token 刷新链路。"}]

    client = Mock()

    def fake_create(**kwargs):
        with lock:
            thread_ids.add(threading.get_ident())
        time.sleep(0.03)
        return SimpleNamespace(
            status="completed",
            output=[],
            output_text="L4 报告 ValueError: expired signature，services/auth/token.py:57 验签过期。",
            model="m",
        )

    client.responses.create.side_effect = fake_create

    result = run_multi_agent(
        client,
        "m",
        "为什么鉴权失败？",
        log,
        repo_path=None,
        knowledge_fn=slow_knowledge_fn,
    )

    git_sub = result["subagents"]["git_diff"]
    assert git_sub["status"] == "no_repo_bound"
    assert git_sub["repo_bound"] is False
    assert git_sub["inferred_files"][0]["path"] == "services/auth/token.py"
    assert git_sub["inferred_files"][0]["source_line"] == 57
    assert len(thread_ids) >= 2
    assert result["model_calls"] == 2


def test_checkpoint_resume_skips_completed_subagents_without_repeating_llm_calls(tmp_path: Path):
    repo, head_sha = _create_breaking_repo(tmp_path)
    log = (
        "Traceback (most recent call last):\n"
        '  File "src/orders/checkout.py", line 2, in finalize_order\n'
        "KeyError: 'promo'\n"
    )

    first_client = Mock()
    first_client.responses.create.side_effect = [
        SimpleNamespace(status="completed", output=[], output_text="L3 KeyError promo", model="m"),
        SimpleNamespace(status="completed", output=[], output_text="汇总结论：L3 KeyError", model="m"),
    ]
    checkpoints: dict[str, dict] = {}
    run_agent(
        first_client,
        "m",
        "排查报错",
        log,
        repo_path=repo,
        commit_sha=head_sha,
        on_step=lambda step, data: checkpoints.setdefault(step, data),
    )
    assert first_client.responses.create.call_count == 2

    # Simulate crash after the 3 parallel sub-agents finished, before supervisor_summarize
    partial_checkpoints = {
        k: checkpoints[k]
        for k in ("denoise_and_route", "log_analysis_agent", "git_diff_agent", "knowledge_search_agent")
    }
    resumed_client = Mock()
    resumed_client.responses.create.side_effect = [
        SimpleNamespace(
            status="completed",
            output=[],
            output_text="断点恢复后主控汇总：L3 KeyError 已关联 Git 提交。",
            model="m",
        )
    ]
    resumed_steps: list[str] = []
    resumed = run_agent(
        resumed_client,
        "m",
        "排查报错",
        log,
        repo_path=repo,
        commit_sha=head_sha,
        resume_checkpoints=partial_checkpoints,
        on_step=lambda step, _: resumed_steps.append(step),
    )
    # Only supervisor_summarize needed a model call upon resume!
    assert resumed_client.responses.create.call_count == 1
    assert resumed_steps == ["supervisor_summarize"]
    assert "断点恢复后主控汇总" in resumed["answer"]
    assert set(resumed["resumed_from_steps"]) == set(partial_checkpoints.keys())
