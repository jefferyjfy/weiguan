from guanwei.config import MAX_CONTEXT_CHARS
from guanwei.agent.prompts import SYSTEM_PROMPT

def build_messages(
    question: str,
    log_text: str,
    history: list[dict[str, str]] | None = None,
    *, first_line: int = 1,
) -> list[dict[str, str]]:
    """Construct the entire context explicitly; history is not account chat history."""
    if not question.strip() or not log_text.strip():
        raise ValueError("问题和日志都不能为空。")
    previous = []
    for message in history or []:
        if message.get("role") not in {"user", "assistant"}:
            raise ValueError("历史记录只接受 user 或 assistant，不接受注入 system/tool。")
        if not isinstance(message.get("content"), str):
            raise ValueError("历史消息内容必须是文本。")
        previous.append({"role": message["role"], "content": message["content"]})
    lines = log_text.replace("\r\n", "\n").removesuffix("\n").split("\n")
    numbered = "\n".join(f"L{i}: {line}" for i, line in enumerate(lines, first_line))
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        *previous,
        {"role": "user", "content": f"问题：{question}\n\n待分析日志（行号仅指本次输入）：\n{numbered}"},
    ]
    if sum(len(message["content"]) for message in messages) > MAX_CONTEXT_CHARS:
        raise ValueError("上下文超过示例的 16000 字符上限；请明确选取片段，不会自动截断。")
    return messages
