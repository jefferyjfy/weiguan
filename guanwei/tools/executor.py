import json
from guanwei.tools.log_search import search_logs

try:
    from langchain_core.tools import tool
except ModuleNotFoundError as exc:
    if exc.name != "langchain_core":
        raise
    tool = None


def execute_search(call, log):
    if call.name != "search_logs":
        raise ValueError("Unexpected tool request")
    arguments = json.loads(call.arguments)
    if not isinstance(arguments, dict) or set(arguments) != {"query"}:
        raise ValueError("Expected exactly one query argument")
    query = arguments["query"]
    if not isinstance(query, str):
        raise ValueError("Invalid search query")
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
