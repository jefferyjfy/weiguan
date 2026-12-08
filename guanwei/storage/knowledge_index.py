"""Shared index location, lexical token format and persistent Chroma client."""
import re
import os
from functools import lru_cache

from guanwei.config import PROJECT_ROOT

ROOT = PROJECT_ROOT / ".cache" / "knowledge"


def terms(text):
    import jieba
    # Hex encoding keeps punctuation in identifiers such as DB-01 intact in FTS5.
    for part in re.findall(r"[a-z0-9]+(?:[-_.][a-z0-9]+)*|[\u3400-\u9fff]+", text.lower()):
        if part.isascii():
            yield part.encode().hex()
            if any(sep in part for sep in ("-", "_", ".")):
                for sub in re.split(r"[-_.]+", part):
                    if len(sub) >= 2 and sub != part:
                        yield sub.encode().hex()
        else:
            for term in jieba.cut_for_search(part):
                yield term.encode().hex()


@lru_cache(maxsize=2)
def client(folder):
    import chromadb
    path = str((folder / "vectors").resolve())
    # The native HNSW loader in Chroma 1.5.9 on Windows cannot reopen a
    # persisted graph through a non-ASCII absolute path. The same files load
    # through an ASCII relative path when launched from the project directory.
    if os.name == "nt" and not path.isascii():
        try:
            relative = os.path.relpath(path)
        except ValueError:  # The working directory can be on another drive.
            relative = path
        if relative.isascii():
            path = relative
    return chromadb.PersistentClient(path=path)
