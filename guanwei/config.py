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

GITHUB_API_BASE = "https://api.github.com"
DEFAULT_ALERT_DEBOUNCE_SECONDS = 60
DEFAULT_IDEMPOTENCY_TTL_SECONDS = 3600
DEFAULT_ERROR_CACHE_TTL_SECONDS = 300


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


def get_database_url() -> str | None:
    """Return configured PostgreSQL DSN when present, else None for local SQLite."""
    raw = os.environ.get("DATABASE_URL", "").strip()
    if raw.startswith(("postgresql://", "postgres://")):
        return raw
    return None


def get_redis_url() -> str | None:
    """Return configured Redis connection URL when present."""
    raw = os.environ.get("REDIS_URL", "").strip()
    return raw or None


def get_milvus_uri() -> str | None:
    """Return configured Milvus server URI when present."""
    raw = os.environ.get("MILVUS_URI", "").strip()
    return raw or None


def get_github_settings() -> dict[str, str]:
    """Read GitHub API & Webhook integration settings from environment."""
    return {
        "token": os.environ.get("GITHUB_TOKEN", "").strip(),
        "repo": os.environ.get("GITHUB_REPO", "").strip(),
        "webhook_secret": os.environ.get("GITHUB_WEBHOOK_SECRET", "").strip(),
        "api_base": os.environ.get("GITHUB_API_BASE", GITHUB_API_BASE).strip() or GITHUB_API_BASE,
    }
