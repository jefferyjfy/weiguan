from guanwei.tools.executor import tool, make_search_tool
from guanwei.tools.log_search import MAX_WINDOW_RADIUS

SEARCH = {
    "type": "function", "name": "search_logs",
    "description": "Search this task's log for a literal substring, ignoring case. Empty query lists the first lines.",
    "parameters": {"type": "object", "properties": {"query": {"type": "string"}},
                   "required": ["query"], "additionalProperties": False},
    "strict": True,
}

if tool is not None:
    from langchain_core.utils.function_calling import convert_to_openai_function
    SEARCH = {"type": "function", **convert_to_openai_function(make_search_tool(""), strict=True)}

READ_LOG_WINDOW = {
    "type": "function", "name": "read_log_window",
    "description": "Read nearby physical lines from this task's log. Use radius 10 by default.",
    "parameters": {
        "type": "object",
        "properties": {
            "center_line": {"type": "integer", "minimum": 1},
            "radius": {"type": "integer", "minimum": 0, "maximum": MAX_WINDOW_RADIUS},
        },
        "required": ["center_line", "radius"], "additionalProperties": False,
    },
    "strict": True,
}

LOG_TOOLS = [SEARCH, READ_LOG_WINDOW]
LOG_TOOL_NAMES = frozenset(spec["name"] for spec in LOG_TOOLS)
