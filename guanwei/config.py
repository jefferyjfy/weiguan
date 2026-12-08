import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
PUBLIC_LOGS = PROJECT_ROOT / ".cache" / "public_logs"
API_BASE = "https://api.openai.com/v1"
DEFAULT_MODEL = "gpt-6.2-sol"
MAX_CONTEXT_CHARS = 16_000
MAX_CI_LOG_CHARS = 2_000_000
CI_FULL_TEXT_CHARS = 6000  # Inclusive, after adding L<n> line numbers.
LOCAL_CREDENTIALS = PROJECT_ROOT / ".secrets" / "openai.json"
DB = PROJECT_ROOT / ".cache" / "log_tasks.db"
MAX_AGENT_TURNS = 4
MAX_OUTPUT_TOKENS = 1500
MODEL_TIMEOUT = 30
WORKER_COUNT = 10


def get_worker_count():
    """Read the thread count at startup; environment overrides the default."""
    raw = os.environ.get("AGENT_WORKER_COUNT", str(WORKER_COUNT))
    try:
        count = int(raw)
    except ValueError:
        raise ValueError("AGENT_WORKER_COUNT must be an integer from 1 to 64") from None
    if not 1 <= count <= 64:
        raise ValueError("AGENT_WORKER_COUNT must be an integer from 1 to 64")
    return count
