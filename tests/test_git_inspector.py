"""Unit tests for read-only local Git source, blame, diff, and security boundary checks."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from guanwei.tools.executor import (
    SearchArgumentError,
    execute_git_file_or_blame,
    execute_git_recent_diff,
)
from guanwei.tools.git_inspector import (
    GitInspectorError,
    GitSecurityError,
    inspect_git_File_or_blame,
    inspect_git_file_or_blame,
    inspect_git_recent_diff,
    match_candidate_path_in_repo,
    resolve_repo_root,
)
from guanwei.tools.registry import GIT_TOOL_NAMES, GIT_TOOLS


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


@pytest.fixture()
def sample_git_repo(tmp_path: Path) -> dict[str, object]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.name", "Alice Dev")
    _git(repo, "config", "user.email", "alice@example.com")

    calc_file = repo / "src" / "payment" / "calc.py"
    calc_file.parent.mkdir(parents=True)
    calc_file.write_text(
        "def compute_share(total_cents: int, shares: int) -> float:\n"
        "    if shares <= 0:\n"
        "        return 0.0\n"
        "    return total_cents / shares\n",
        encoding="utf-8",
    )
    _git(repo, "add", "src/payment/calc.py")
    _git(repo, "commit", "-m", "feat(payment): initial safe share calculation")
    first_sha = _git(repo, "rev-parse", "HEAD")

    # Second commit introduces a divide-by-zero regression and an accidental secret comment
    calc_file.write_text(
        "def compute_share(total_cents: int, shares: int) -> float:\n"
        "    # temporary debug token api_key=sk-proj-supersecretkey999\n"
        "    active_shares = shares - shares\n"
        "    return total_cents / active_shares\n",
        encoding="utf-8",
    )
    _git(repo, "add", "src/payment/calc.py")
    _git(repo, "commit", "-m", "refactor(payment): remove zero guard on shares")
    second_sha = _git(repo, "rev-parse", "HEAD")

    outside_file = tmp_path / "outside_secret.txt"
    outside_file.write_text("MUST_NEVER_BE_READ", encoding="utf-8")

    return {
        "repo": repo,
        "first_sha": first_sha,
        "second_sha": second_sha,
        "outside_file": outside_file,
    }


def test_inspect_file_or_blame_reads_source_lines_blame_and_redacts_secrets(sample_git_repo):
    repo = sample_git_repo["repo"]
    first_sha = sample_git_repo["first_sha"]
    second_sha = sample_git_repo["second_sha"]

    assert inspect_git_File_or_blame is inspect_git_file_or_blame

    current = inspect_git_file_or_blame(repo, "src/payment/calc.py", center_line=4, radius=3)
    assert current["ok"] is True
    assert current["file_path"] == "src/payment/calc.py"
    assert current["commit"] == second_sha
    assert current["total_lines"] == 4
    assert "sk-proj-supersecretkey999" not in json.dumps(current)
    line_map = {row["line"]: row for row in current["lines"]}
    assert "total_cents / active_shares" in line_map[4]["code"]
    assert line_map[4]["short_sha"] == second_sha[:8]
    assert line_map[4]["author"] == "Alice Dev"
    assert "remove zero guard" in line_map[4]["summary"]

    # Historical commit snapshot reads Commit 1 cleanly
    historical = inspect_git_file_or_blame(
        repo, "src/payment/calc.py", center_line=2, radius=3, commit_sha=first_sha
    )
    assert historical["ok"] is True
    assert any("if shares <= 0:" in row["code"] for row in historical["lines"])


def test_inspect_recent_diff_captures_commits_patches_and_uncommitted_changes(sample_git_repo):
    repo: Path = sample_git_repo["repo"]
    calc_file = repo / "src" / "payment" / "calc.py"
    calc_file.write_text(
        calc_file.read_text(encoding="utf-8") + "\n# hotfix note password=uncommitted_secret\n",
        encoding="utf-8",
    )

    diff_res = inspect_git_recent_diff(repo, "src/payment/calc.py", max_commits=5)
    assert diff_res["ok"] is True
    assert len(diff_res["recent_commits"]) == 2
    assert diff_res["recent_commits"][0]["subject"] == "refactor(payment): remove zero guard on shares"
    assert "+    active_shares = shares - shares" in diff_res["diff_excerpt"]
    assert "sk-proj-supersecretkey999" not in diff_res["diff_excerpt"]
    assert "hotfix note" in diff_res["uncommitted_diff"]
    assert "uncommitted_secret" not in diff_res["uncommitted_diff"]


def test_security_rejects_traversal_outside_paths_and_git_flag_injection(sample_git_repo):
    repo: Path = sample_git_repo["repo"]
    outside_file: Path = sample_git_repo["outside_file"]

    with pytest.raises(GitSecurityError) as err_trav:
        inspect_git_file_or_blame(repo, "../outside_secret.txt")
    assert err_trav.value.code == "path_traversal"

    with pytest.raises(GitSecurityError) as err_abs:
        inspect_git_file_or_blame(repo, str(outside_file))
    assert err_abs.value.code == "path_outside_repo"

    for unsafe_flag in ("--output=/tmp/pwn", "-L1,2"):
        with pytest.raises(GitSecurityError) as err_opt:
            inspect_git_recent_diff(repo, unsafe_flag)
        assert err_opt.value.code == "option_injection"

    for unsafe_ref in ("--exec=evil", "HEAD..main", "HEAD@{0}", "main:src/x.py"):
        with pytest.raises(GitSecurityError) as err_ref:
            inspect_git_recent_diff(repo, "src/payment/calc.py", commit_sha=unsafe_ref)
        assert err_ref.value.code == "invalid_commit_ref"

    # Container path suffix mapping works inside repo and blocks traversal
    resolved_root = resolve_repo_root(repo)
    assert match_candidate_path_in_repo(resolved_root, "/app/src/payment/calc.py") == "src/payment/calc.py"
    assert match_candidate_path_in_repo(resolved_root, "../../outside_secret.txt") is None


def test_git_tools_registry_and_executor_strict_argument_validation(sample_git_repo):
    repo: Path = sample_git_repo["repo"]
    assert GIT_TOOL_NAMES == {"inspect_git_file_or_blame", "inspect_git_recent_diff"}
    assert all(spec["strict"] is True and spec["parameters"]["additionalProperties"] is False for spec in GIT_TOOLS)

    valid_blame_call = SimpleNamespace(
        name="inspect_git_file_or_blame",
        arguments=json.dumps({"file_path": "src/payment/calc.py", "center_line": 3, "radius": 2}),
    )
    args, blame_out = execute_git_file_or_blame(valid_blame_call, repo)
    assert args["center_line"] == 3 and blame_out["ok"] is True

    valid_diff_call = SimpleNamespace(
        name="inspect_git_recent_diff",
        arguments=json.dumps({"file_path": "src/payment/calc.py", "max_commits": 2}),
    )
    diff_args, diff_out = execute_git_recent_diff(valid_diff_call, repo)
    assert diff_args["max_commits"] == 2 and len(diff_out["recent_commits"]) == 2

    bad_call = SimpleNamespace(
        name="inspect_git_recent_diff",
        arguments=json.dumps({"file_path": "src/payment/calc.py", "max_commits": 2, "extra": 1}),
    )
    with pytest.raises(SearchArgumentError) as err:
        execute_git_recent_diff(bad_call, repo)
    assert err.value.code == "extra_fields"
