"""Verify real keyword and Chroma rankings before fusion, without an LLM."""
from importlib.metadata import version
from unittest.mock import patch

from guanwei.retrieval import runbooks


def main():
    for query, expected in [("502 upstream", "HTTP-01"), ("连接池", "DB-01"),
                            ("nxdomain", "DNS-01"), ("OOMKilled", "MEM-01")]:
        with patch.object(runbooks, "fuse", wraps=runbooks.fuse) as fusion:
            cards = runbooks.retrieve(query, hybrid=True)
        lexical, dense = fusion.call_args.args
        if not (lexical[0] == dense[0] == cards[0]["id"] == expected):
            raise RuntimeError(f"Unexpected rankings: {lexical}, {dense}")
        print(f"BM25 + Chroma + RRF: {expected} OK")
    print("ChromaDB", version("chromadb"), "verified")


if __name__ == "__main__":
    main()
