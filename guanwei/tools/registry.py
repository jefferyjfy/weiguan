from guanwei.tools.executor import tool, make_search_tool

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
