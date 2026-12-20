from guanwei.tools.executor import tool, make_search_tool
from guanwei.tools.git_inspector import MAX_RECENT_COMMITS, MAX_SOURCE_RADIUS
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

INSPECT_GIT_FILE_OR_BLAME = {
    "type": "function",
    "name": "inspect_git_file_or_blame",
    "description": (
        "Read numbered source lines and git blame metadata around a source line "
        "in the local Git repository."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "file_path": {"type": "string"},
            "center_line": {"type": "integer", "minimum": 1},
            "radius": {"type": "integer", "minimum": 0, "maximum": MAX_SOURCE_RADIUS},
        },
        "required": ["file_path", "center_line", "radius"],
        "additionalProperties": False,
    },
    "strict": True,
}

INSPECT_GIT_RECENT_DIFF = {
    "type": "function",
    "name": "inspect_git_recent_diff",
    "description": (
        "Inspect recent git commits and unified diff hunks for a file path "
        "(or empty string for repository-wide recent commits)."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "file_path": {"type": "string"},
            "max_commits": {"type": "integer", "minimum": 1, "maximum": MAX_RECENT_COMMITS},
        },
        "required": ["file_path", "max_commits"],
        "additionalProperties": False,
    },
    "strict": True,
}

LOG_TOOLS = [SEARCH, READ_LOG_WINDOW]
LOG_TOOL_NAMES = frozenset(spec["name"] for spec in LOG_TOOLS)

GIT_TOOLS = [INSPECT_GIT_FILE_OR_BLAME, INSPECT_GIT_RECENT_DIFF]
GIT_TOOL_NAMES = frozenset(spec["name"] for spec in GIT_TOOLS)

ALL_TOOLS = [*LOG_TOOLS, *GIT_TOOLS]
ALL_TOOL_NAMES = LOG_TOOL_NAMES | GIT_TOOL_NAMES
