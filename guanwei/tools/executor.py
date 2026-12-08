import json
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
    if call.name != name:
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


def make_search_tool(log):
    """Capture only the current task's log for the model-facing tool."""
    @tool("search_logs")
    def scoped_search(query: str) -> dict:
        """Search this task's log for a literal substring, ignoring case. Empty query lists the first lines."""
        return search_logs(log, query)
    return scoped_search
