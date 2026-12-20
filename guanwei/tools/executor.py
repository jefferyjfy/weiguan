import json
from guanwei.tools.git_inspector import inspect_git_file_or_blame, inspect_git_recent_diff
from guanwei.tools.log_search import SearchArgumentError, read_log_window, search_logs

try:
    from langchain_core.tools import tool
except ModuleNotFoundError as exc:
    if exc.name != "langchain_core":
        raise
    tool = None


def _unique_fields(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError("Duplicate argument field")
    return values


def _arguments(call, name, fields):
    allowed_names = name if isinstance(name, (set, frozenset, tuple)) else {name}
    if call.name not in allowed_names:
        raise ValueError("Unexpected tool request")
    try:
        arguments = json.loads(call.arguments, object_pairs_hook=_unique_fields)
    except (TypeError, ValueError, RecursionError):
        raise SearchArgumentError("invalid_json", "Arguments must be a JSON object.") from None
    if not isinstance(arguments, dict):
        raise SearchArgumentError("invalid_object", "Expected an object of tool arguments.")
    if fields - arguments.keys():
        raise SearchArgumentError("missing_field", "A required field is missing.")
    if arguments.keys() - fields:
        raise SearchArgumentError("extra_fields", "Unexpected argument fields.")
    return arguments


def execute_window(call, log):
    arguments = _arguments(call, "read_log_window", {"center_line", "radius"})
    return arguments, read_log_window(log, **arguments)


def execute_search(call, log):
    query = _arguments(call, "search_logs", {"query"})["query"]
    if not isinstance(query, str):
        raise SearchArgumentError("invalid_type", "The query field must be a string.")
    if tool is None:
        return query, search_logs(log, query)

    scoped_search = make_search_tool(log)
    return query, scoped_search.invoke({"query": query})


def execute_git_file_or_blame(call, repo_path, *, commit_sha=None):
    arguments = _arguments(
        call,
        {"inspect_git_file_or_blame", "inspect_git_File_or_blame"},
        {"file_path", "center_line", "radius"},
    )
    evidence = inspect_git_file_or_blame(
        repo_path,
        arguments["file_path"],
        center_line=arguments["center_line"],
        radius=arguments["radius"],
        commit_sha=commit_sha,
    )
    return arguments, evidence


def execute_git_recent_diff(call, repo_path, *, commit_sha=None):
    arguments = _arguments(call, "inspect_git_recent_diff", {"file_path", "max_commits"})
    file_path = arguments["file_path"]
    if not isinstance(file_path, str):
        raise SearchArgumentError("invalid_type", "The file_path field must be a string.")
    evidence = inspect_git_recent_diff(
        repo_path,
        file_path=file_path.strip() or None,
        commit_sha=commit_sha,
        max_commits=arguments["max_commits"],
    )
    return arguments, evidence


def make_search_tool(log):
    """Capture only the current task's log for the model-facing tool."""
    @tool("search_logs")
    def scoped_search(query: str) -> dict:
        """Search this task's log for a literal substring, ignoring case. Empty query lists the first lines."""
        return search_logs(log, query)
    return scoped_search
