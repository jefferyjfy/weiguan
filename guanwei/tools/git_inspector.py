"""Read-only local Git source, blame, and recent diff inspection tools.

Security guarantees:
  - ``subprocess.run(["git", ...], shell=False, timeout=...)`` with ``GIT_TERMINAL_PROMPT=0``.
  - Strict repository-root containment check preventing ``..`` traversal, absolute external
    paths, symlink escapes, and leading-dash ``git`` option injection.
  - Multiline secret redaction on all returned source lines, commit subjects, and diffs.
"""
from __future__ import annotations

import os
from pathlib import Path, PurePosixPath
import re
import subprocess
from typing import Any

from guanwei.security.redaction import redact
from guanwei.tools.log_search import SearchArgumentError

DEFAULT_GIT_TIMEOUT = 8.0
MAX_SOURCE_RADIUS = 50
MAX_RECENT_COMMITS = 15
_COMMIT_REF_RE = re.compile(r"^[A-Za-z0-9._/~^][A-Za-z0-9._/~^-]{0,127}$")
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:[/\\]")


class GitInspectorError(SearchArgumentError):
    """Static validation or operational error from local Git inspection."""


class GitSecurityError(GitInspectorError):
    """Raised when a file path or commit reference violates repository security bounds."""


def _git_env() -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_OPTIONAL_LOCKS"] = "0"
    return env


def _run_git(
    repo_dir: Path,
    args: list[str],
    *,
    timeout: float = DEFAULT_GIT_TIMEOUT,
) -> subprocess.CompletedProcess[str]:
    if not (0.1 <= float(timeout) <= 30.0):
        raise GitInspectorError("out_of_range", "timeout must be between 0.1 and 30 seconds.")
    try:
        return subprocess.run(
            ["git", "-C", str(repo_dir), *args],
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=float(timeout),
            check=False,
            env=_git_env(),
        )
    except subprocess.TimeoutExpired as exc:
        raise GitInspectorError("git_timeout", "Git inspection command timed out.") from exc
    except OSError as exc:
        raise GitInspectorError("git_unavailable", "Git executable is unavailable.") from exc


def resolve_repo_root(repo_path: str | Path, *, timeout: float = DEFAULT_GIT_TIMEOUT) -> Path:
    """Validate that ``repo_path`` points inside a real local Git working tree."""
    if not repo_path or not isinstance(repo_path, (str, Path)):
        raise GitInspectorError("invalid_repo", "repo_path must be a non-empty path.")
    candidate = Path(repo_path)
    if not candidate.exists() or not candidate.is_dir():
        raise GitInspectorError("invalid_repo", "Repository directory does not exist.")
    resolved_input = candidate.resolve()

    proc = _run_git(resolved_input, ["rev-parse", "--show-toplevel"], timeout=timeout)
    if proc.returncode != 0 or not proc.stdout.strip():
        raise GitInspectorError("invalid_repo", "Target directory is not a Git repository.")
    toplevel = Path(proc.stdout.strip()).resolve()
    if not (resolved_input == toplevel or resolved_input.is_relative_to(toplevel)):
        raise GitSecurityError("path_outside_repo", "Repository path does not match Git toplevel.")
    return toplevel


def validate_commit_ref(commit_sha: str | None) -> str:
    """Validate a single read-only Git revision ref and block flag/range injection."""
    if commit_sha is None or (isinstance(commit_sha, str) and not commit_sha.strip()):
        return "HEAD"
    if not isinstance(commit_sha, str):
        raise GitInspectorError("invalid_type", "commit_sha must be a string.")
    ref = commit_sha.strip()
    if (
        ref.startswith("-")
        or ".." in ref
        or "@{" in ref
        or ":" in ref
        or "\\" in ref
        or not _COMMIT_REF_RE.match(ref)
    ):
        raise GitSecurityError("invalid_commit_ref", "Invalid or unsafe Git commit reference.")
    return ref


def resolve_safe_relpath(repo_root: Path, file_path: str) -> str:
    """Normalize ``file_path`` to a safe repository-relative POSIX path or raise ``GitSecurityError``."""
    if not isinstance(file_path, str) or not file_path.strip():
        raise GitInspectorError("invalid_path", "file_path must be a non-empty string.")
    if any(ch in file_path for ch in ("\x00", "\r", "\n")):
        raise GitSecurityError("invalid_path", "Control characters are forbidden in file_path.")

    raw = file_path.strip()
    if raw.startswith("-"):
        raise GitSecurityError("option_injection", "file_path must not start with '-'.")

    normalized = raw.replace("\\", "/")
    posix_parts = PurePosixPath(normalized).parts
    if ".." in posix_parts:
        raise GitSecurityError("path_traversal", "Path traversal outside repository root is forbidden.")

    is_abs = normalized.startswith("/") or bool(_WIN_DRIVE_RE.match(raw)) or Path(raw).is_absolute()
    if is_abs:
        resolved_target = Path(raw).resolve()
        if resolved_target == repo_root or not resolved_target.is_relative_to(repo_root):
            raise GitSecurityError("path_outside_repo", "Target path is outside repository root.")
        return resolved_target.relative_to(repo_root).as_posix()

    while normalized.startswith("./"):
        normalized = normalized[2:]
    normalized = normalized.lstrip("/")
    if not normalized or normalized == ".":
        raise GitInspectorError("invalid_path", "file_path must reference a file inside the repository.")

    resolved_target = (repo_root / normalized).resolve()
    if resolved_target == repo_root or not resolved_target.is_relative_to(repo_root):
        raise GitSecurityError("path_outside_repo", "Target path resolves outside repository root.")

    rel_posix = PurePosixPath(normalized).as_posix()
    if rel_posix.startswith("-"):
        raise GitSecurityError("option_injection", "file_path must not start with '-'.")
    return rel_posix


def match_candidate_path_in_repo(
    repo_root: Path,
    raw_stack_path: str,
    *,
    commit_sha: str | None = None,
    timeout: float = DEFAULT_GIT_TIMEOUT,
) -> str | None:
    """Safely map a stack-trace path (including container prefixes like ``/app/src/foo.py``) into ``repo_root``."""
    if not isinstance(raw_stack_path, str) or not raw_stack_path.strip():
        return None
    ref = validate_commit_ref(commit_sha)
    cleaned = raw_stack_path.strip().replace("\\", "/")
    if any(ch in cleaned for ch in ("\x00", "\r", "\n")):
        return None

    # Strip Windows drive letter if present before testing suffixes
    if _WIN_DRIVE_RE.match(cleaned):
        cleaned = cleaned[2:]
    parts = [p for p in cleaned.split("/") if p and p != "."]
    if not parts or ".." in parts:
        return None

    # First check if the full path is already an absolute path inside repo_root
    try:
        full_path = Path(raw_stack_path)
        if full_path.is_absolute():
            resolved = full_path.resolve()
            if resolved != repo_root and resolved.is_relative_to(repo_root):
                rel = resolved.relative_to(repo_root).as_posix()
                if resolved.is_file() or _git_blob_exists(repo_root, ref, rel, timeout=timeout):
                    return rel
    except OSError:
        pass

    # Progressively test suffix subpaths (e.g. /app/guanwei/tools/x.py -> guanwei/tools/x.py)
    for idx in range(len(parts)):
        candidate_rel = "/".join(parts[idx:])
        if candidate_rel.startswith("-"):
            continue
        try:
            safe_rel = resolve_safe_relpath(repo_root, candidate_rel)
        except GitInspectorError:
            continue
        if (repo_root / safe_rel).is_file() or _git_blob_exists(repo_root, ref, safe_rel, timeout=timeout):
            return safe_rel
    return None


def _git_blob_exists(repo_root: Path, ref: str, rel_posix: str, *, timeout: float) -> bool:
    proc = _run_git(repo_root, ["cat-file", "-e", f"{ref}:{rel_posix}"], timeout=timeout)
    return proc.returncode == 0


def _parse_porcelain_blame(stdout: str) -> dict[int, dict[str, str]]:
    """Parse ``git blame --porcelain`` output keyed by final 1-based line number."""
    commits: dict[str, dict[str, str]] = {}
    per_line: dict[int, dict[str, str]] = {}
    current_sha: str | None = None
    current_final_line: int | None = None

    for raw_line in stdout.splitlines():
        if current_sha is None:
            parts = raw_line.split()
            if len(parts) >= 3 and len(parts[0]) == 40 and all(c in "0123456789abcdef" for c in parts[0]):
                current_sha = parts[0]
                current_final_line = int(parts[2])
                commits.setdefault(current_sha, {"short_sha": current_sha[:8], "author": "", "summary": ""})
        elif raw_line.startswith("\t"):
            if current_sha and current_final_line is not None:
                per_line[current_final_line] = dict(commits[current_sha])
            current_sha = None
            current_final_line = None
        elif current_sha:
            meta = commits[current_sha]
            if raw_line.startswith("author "):
                meta["author"] = redact(raw_line[len("author "):].strip())
            elif raw_line.startswith("summary "):
                meta["summary"] = redact(raw_line[len("summary "):].strip())
    return per_line


def inspect_git_file_or_blame(
    repo_path: str | Path,
    file_path: str,
    *,
    center_line: int | None = None,
    radius: int = 15,
    commit_sha: str | None = None,
    include_blame: bool = True,
    timeout: float = DEFAULT_GIT_TIMEOUT,
) -> dict[str, Any]:
    """Read numbered source lines and optional ``git blame`` metadata around ``center_line``."""
    if center_line is not None and (type(center_line) is not int or center_line < 1):
        raise GitInspectorError("invalid_type", "center_line must be a positive integer.")
    if type(radius) is not int or not (0 <= radius <= MAX_SOURCE_RADIUS):
        raise GitInspectorError("out_of_range", f"radius must be an integer between 0 and {MAX_SOURCE_RADIUS}.")

    repo_root = resolve_repo_root(repo_path, timeout=timeout)
    ref = validate_commit_ref(commit_sha)
    rel_posix = resolve_safe_relpath(repo_root, file_path)

    head_proc = _run_git(repo_root, ["rev-parse", "--verify", ref], timeout=timeout)
    resolved_commit = head_proc.stdout.strip() if head_proc.returncode == 0 else ref

    # Prefer working tree when commit_sha is omitted so uncommitted local breaks are visible;
    # otherwise read the exact snapshot from Git object storage.
    source_origin = "commit"
    content: str | None = None
    worktree_file = (repo_root / rel_posix).resolve()
    if commit_sha is None and worktree_file.is_relative_to(repo_root) and worktree_file.is_file():
        content = worktree_file.read_text(encoding="utf-8", errors="replace")
        source_origin = "worktree"
    else:
        show_proc = _run_git(repo_root, ["show", f"{ref}:{rel_posix}"], timeout=timeout)
        if show_proc.returncode == 0:
            content = show_proc.stdout

    if content is None:
        return {
            "ok": False,
            "status": "file_not_found",
            "repo_root": str(repo_root),
            "file_path": rel_posix,
            "commit": resolved_commit,
            "lines": [],
        }

    redacted_lines = redact(content).splitlines()
    total_lines = len(redacted_lines)
    if total_lines == 0:
        return {
            "ok": True,
            "status": "empty_file",
            "source_origin": source_origin,
            "repo_root": str(repo_root),
            "file_path": rel_posix,
            "commit": resolved_commit,
            "start_line": 0,
            "end_line": 0,
            "total_lines": 0,
            "lines": [],
        }

    anchor = min(center_line or 1, total_lines)
    start_line = max(1, anchor - radius)
    end_line = min(total_lines, anchor + radius)

    blame_by_line: dict[int, dict[str, str]] = {}
    if include_blame:
        blame_args = ["blame", "--porcelain", "-L", f"{start_line},{end_line}"]
        if commit_sha is not None:
            blame_args.append(ref)
        blame_args.extend(["--", rel_posix])
        blame_proc = _run_git(repo_root, blame_args, timeout=timeout)
        if blame_proc.returncode == 0:
            blame_by_line = _parse_porcelain_blame(blame_proc.stdout)

    lines_out: list[dict[str, Any]] = []
    for ln in range(start_line, end_line + 1):
        row: dict[str, Any] = {
            "line": ln,
            "code": redacted_lines[ln - 1][:500],
        }
        if ln in blame_by_line:
            row.update(blame_by_line[ln])
        lines_out.append(row)

    return {
        "ok": True,
        "status": "ok",
        "source_origin": source_origin,
        "repo_root": str(repo_root),
        "file_path": rel_posix,
        "commit": resolved_commit,
        "center_line": anchor,
        "start_line": start_line,
        "end_line": end_line,
        "total_lines": total_lines,
        "lines": lines_out,
    }


# Alias preserving exact capitalization mentioned in specification docs if imported by that name.
inspect_git_File_or_blame = inspect_git_file_or_blame


def inspect_git_recent_diff(
    repo_path: str | Path,
    file_path: str | None = None,
    *,
    commit_sha: str | None = None,
    max_commits: int = 5,
    max_diff_chars: int = 4000,
    timeout: float = DEFAULT_GIT_TIMEOUT,
) -> dict[str, Any]:
    """Inspect recent ``git log`` commits and unified ``git diff`` hunks for a file or repository."""
    if type(max_commits) is not int or not (1 <= max_commits <= MAX_RECENT_COMMITS):
        raise GitInspectorError("out_of_range", f"max_commits must be an integer from 1 to {MAX_RECENT_COMMITS}.")
    if type(max_diff_chars) is not int or not (200 <= max_diff_chars <= 20_000):
        raise GitInspectorError("out_of_range", "max_diff_chars must be an integer from 200 to 20000.")

    repo_root = resolve_repo_root(repo_path, timeout=timeout)
    ref = validate_commit_ref(commit_sha)
    rel_posix = resolve_safe_relpath(repo_root, file_path) if file_path else None

    path_tail = ["--", rel_posix] if rel_posix else []

    log_proc = _run_git(
        repo_root,
        [
            "log",
            f"-n{max_commits}",
            "--date=iso-strict",
            "--pretty=format:%H%x1f%h%x1f%an%x1f%ad%x1f%s",
            ref,
            *path_tail,
        ],
        timeout=timeout,
    )
    recent_commits: list[dict[str, str]] = []
    if log_proc.returncode == 0 and log_proc.stdout.strip():
        for row in log_proc.stdout.splitlines():
            parts = row.split("\x1f")
            if len(parts) == 5:
                sha, short_sha, author, date_iso, subject = parts
                recent_commits.append({
                    "sha": sha,
                    "short_sha": short_sha,
                    "author": redact(author),
                    "date": date_iso,
                    "subject": redact(subject),
                })

    patch_commits = min(max_commits, 3)
    patch_proc = _run_git(
        repo_root,
        [
            "log",
            f"-n{patch_commits}",
            "-p",
            "--unified=3",
            "--no-color",
            "--pretty=format:commit %h (%ad) %s",
            "--date=short",
            ref,
            *path_tail,
        ],
        timeout=timeout,
    )
    raw_patch = redact(patch_proc.stdout) if patch_proc.returncode == 0 else ""

    uncommitted_diff = ""
    if commit_sha is None:
        wt_proc = _run_git(
            repo_root,
            ["diff", "--unified=3", "--no-color", "HEAD", *path_tail],
            timeout=timeout,
        )
        if wt_proc.returncode == 0 and wt_proc.stdout.strip():
            uncommitted_diff = redact(wt_proc.stdout)[: max_diff_chars // 2]

    truncated = len(raw_patch) > max_diff_chars
    diff_excerpt = raw_patch[:max_diff_chars]

    return {
        "ok": True,
        "repo_root": str(repo_root),
        "file_path": rel_posix,
        "commit": recent_commits[0]["sha"] if recent_commits else ref,
        "recent_commits": recent_commits,
        "uncommitted_diff": uncommitted_diff,
        "diff_excerpt": diff_excerpt,
        "truncated": truncated,
    }
