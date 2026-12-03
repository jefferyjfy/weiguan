"""Small bilingual runbook collection for local diagnostics."""
from collections import defaultdict
from contextlib import closing
from functools import lru_cache
from importlib.util import find_spec
import re
import sqlite3
from threading import Lock

# Each card is one retrieval unit. Aliases also define the coordinates of
# the offline concept vector used by the optional Chroma collection.
CARDS = {
    "DB-01": ("database db postgres mysql connection pool 数据库 连接池", "核对同一请求的数据库连接耗时、连接池占用和等待数。"),
    "DNS-01": ("dns getaddrinfo nxdomain resolution 域名 解析", "核对失败的主机名、解析耗时及同机其他请求的解析结果。"),
    "HTTP-01": ("503 502 upstream gateway 网关 上游", "按请求 ID 对齐网关和上游日志，确认状态码由哪一层返回。"),
    "MEM-01": ("oom oomkilled memory 内存", "对齐进程退出时间、容器内存上限和当时的内存使用记录。"),
}
_lock = Lock()


def tokens(text):
    words = set(re.findall(r"[a-z0-9_]+", text.casefold()))
    for aliases, _ in CARDS.values():
        words.update(word for word in aliases.split() if not word.isascii() and word in text)
    return sorted(words)


def vector(words):
    return [float(len(words.intersection(aliases.split()))) for aliases, _ in CARDS.values()]


def keyword_search(words):
    if not words:
        return []
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE VIRTUAL TABLE cards USING fts5(id UNINDEXED, terms)")
        db.executemany("INSERT INTO cards VALUES (?,?)", [(key, card[0]) for key, card in CARDS.items()])
        query = " OR ".join(f'"{word}"' for word in words)
        return [row[0] for row in db.execute(
            "SELECT id FROM cards WHERE cards MATCH ? ORDER BY bm25(cards), id", (query,)
        )]


@lru_cache(maxsize=1)
def collection():
    import chromadb
    client = chromadb.EphemeralClient()
    index = client.get_or_create_collection("diagnostic_cards_v1", embedding_function=None,
                                            metadata={"hnsw:space": "cosine"})
    index.upsert(ids=list(CARDS), embeddings=[vector(set(card[0].split())) for card in CARDS.values()])
    return index


def fuse(*rankings):
    scores = defaultdict(float)
    for ranking in rankings:
        for rank, key in enumerate(ranking, start=1):
            scores[key] += 1 / (60 + rank)
    return sorted(scores, key=lambda key: (-scores[key], key))


def retrieve_with_trace(text, hybrid=None):
    if hybrid is None:
        hybrid = find_spec("chromadb") is not None
    words = tokens(text)
    lexical = keyword_search(words)
    rankings = [lexical]
    if hybrid and any(embedding := vector(set(words))):
        with _lock:
            index = collection()
        result = index.query(query_embeddings=[embedding], n_results=len(CARDS), include=["distances"])
        rankings.append([key for key, distance in zip(result["ids"][0], result["distances"][0])
                         if distance < 0.9999])
    used = len(rankings) == 2
    def cards(ids):
        return [{"id": key, "guidance": CARDS[key][1]} for key in ids[:2]]

    return {
        "runbooks": cards(fuse(*rankings)),
        "bm25_preview": cards(lexical),
        "retrieval": {
            "mode": "hybrid" if used else "bm25",
            "chroma_status": "queried" if used else ("zero_vector" if hybrid else "disabled"),
            "bm25_ids": lexical,
            "chroma_ids": rankings[1] if used else [],
        },
    }


def retrieve(text, hybrid=False):
    return retrieve_with_trace(text, hybrid)["runbooks"]
