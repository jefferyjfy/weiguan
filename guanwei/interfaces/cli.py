import argparse
from datetime import datetime, timezone
import getpass
import json
import os
from pathlib import Path
import sys

from guanwei.config import API_BASE, DB, DEFAULT_MODEL, LOCAL_CREDENTIALS, MAX_CONTEXT_CHARS
from guanwei.agent.context_builder import build_messages
from guanwei.agent.prompts import SYSTEM_PROMPT
from guanwei.models.client import call_model, read_local_key
from guanwei.security.limits import ModelDisabled, RateLimited, model_context
from guanwei.security.redaction import redact
SAMPLE_LOG = (
    "2026-11-18T10:00:00 INFO request started request_id=demo-1\n"
    "2026-11-18T10:00:02 ERROR database connection timed out request_id=demo-1\n"
    "2026-11-18T10:00:02 ERROR request failed status=503 request_id=demo-1"
)

def read_log_lines(path: Path, first: int, last: int | None) -> str:
    """Read a bounded excerpt without loading preceding lines into memory."""
    selected = bytearray()
    with path.open("rb") as stream:
        line_number = 1
        while last is None or line_number <= last:
            chunk = stream.readline(64_001)
            if not chunk:
                break
            if line_number >= first:
                if len(selected) + len(chunk) > 64_000:
                    raise ValueError("所选日志超过 64000 字节，请缩小行号范围。")
                selected.extend(chunk)
            if chunk.endswith(b"\n") or len(chunk) < 64_001:
                line_number += 1
    if not selected:
        raise ValueError("所选范围没有日志行。")
    return selected.decode("utf-8-sig")

def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default=os.getenv("OPENAI_MODEL", DEFAULT_MODEL))
    parser.add_argument("--question", default="这些日志说明了什么？哪些原因还不能确认？")
    parser.add_argument("--log-file", type=Path, help="将所选 UTF-8 日志内容发送到官方 OpenAI API")
    parser.add_argument("--max-output-tokens", type=int, default=600)
    parser.add_argument("--dry-run", action="store_true", help="仅显示上下文，不请求 API")
    parser.add_argument("--prompt-key", action="store_true", help="在本机终端隐藏输入 Key，仅供本次进程使用")
    parser.add_argument("--start-line", type=int, help="起始源文件行号，从 1 开始")
    parser.add_argument("--end-line", type=int, help="结束源文件行号，包含该行")
    args = parser.parse_args()
    first = args.start_line if args.start_line is not None else 1
    if (args.start_line is not None or args.end_line is not None) and not args.log_file:
        parser.error("行号参数需要配合 --log-file 使用。")
    if first < 1 or (args.end_line is not None and args.end_line < first):
        parser.error("行号必须为正整数，且结束行不得早于起始行。")
    if not args.model.strip() or not 1 <= args.max_output_tokens <= 2_000:
        parser.error("模型名不能为空，输出上限须在 1 到 2000 之间。")
    try:
        if args.log_file:
            if args.start_line is None and args.end_line is None and args.log_file.stat().st_size > 64_000:
                raise ValueError("日志文件超过此连通示例的 64000 字节上限，请明确选取片段。")
            log_text = read_log_lines(args.log_file, first, args.end_line)
        else:
            log_text = SAMPLE_LOG
        messages = build_messages(redact(args.question), redact(log_text), first_line=first)
    except (OSError, UnicodeError, ValueError) as exc:
        print(f"输入错误：{exc}", file=sys.stderr)
        return 2
    metadata = {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "input_kind": "user_selected_log" if args.log_file else "synthetic_connection_example",
    }
    if args.dry_run:
        print(json.dumps({**metadata, "network_verified": False, "model": args.model, "messages": messages}, ensure_ascii=False, indent=2))
        return 0

    # Keep the official key on the official endpoint, even if a different base is in the environment.
    configured_base = os.getenv("OPENAI_BASE_URL") or os.getenv("OPENAI_API_BASE")
    if configured_base and configured_base.rstrip("/") != API_BASE:
        print("此脚本只连接官方 OpenAI API；请先移除本终端的自定义 API 地址。", file=sys.stderr)
        return 2
    try:
        api_key = getpass.getpass("OpenAI API Key（隐藏输入，仅本次使用）：") if args.prompt_key else (os.getenv("OPENAI_API_KEY") or read_local_key())
    except (OSError, ValueError, TypeError, AttributeError):
        print("本地凭证配置无法读取；请检查指定文件，内容不会输出到日志。", file=sys.stderr)
        return 2
    if not api_key or not api_key.strip():
        print("尚未配置 OPENAI_API_KEY。可加 --prompt-key 在本机隐藏输入；不要把 Key 发到聊天。", file=sys.stderr)
        return 2
    try:
        from openai import OpenAI, OpenAIError
    except ImportError:
        print("请先在当前 Python 环境安装项目依赖。", file=sys.stderr)
        return 2
    try:
        with model_context(DB, "local", "cli.diagnosis"), OpenAI(
            api_key=api_key.strip(), base_url=API_BASE, timeout=30.0, max_retries=0
        ) as client:
            result = call_model(client, args.model, messages, args.max_output_tokens)
    except (RateLimited, ModelDisabled) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except OpenAIError as exc:
        # Do not print provider bodies, Authorization headers or request context.
        status = getattr(exc, "status_code", None)
        print(json.dumps({"network_verified": False, "error_type": type(exc).__name__, "http_status": status}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps({**metadata, **result}, ensure_ascii=False, indent=2))
    return 0

if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    raise SystemExit(main())
