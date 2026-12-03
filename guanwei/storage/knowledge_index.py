"""Shared index location, lexical token format and persistent Chroma client."""
import re
from functools import lru_cache

from guanwei.config import PROJECT_ROOT

ROOT = PROJECT_ROOT / ".cache" / "knowledge"


def terms(text):
    import jieba
    # Hex encoding keeps punctuation in identifiers such as DB-01 intact in FTS5.
    for part in re.findall(r"[a-z0-9]+(?:[-_.][a-z0-9]+)*|[\u3400-\u9fff]+", text.lower()):
        for term in ([part] if part.isascii() else jieba.cut_for_search(part)):
            yield term.encode().hex()


@lru_cache(maxsize=2)
def client(folder):
    import chromadb
    return chromadb.PersistentClient(path=str(folder / "vectors"))
