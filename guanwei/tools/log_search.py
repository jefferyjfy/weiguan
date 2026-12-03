def search_logs(log, query):
    needle = query.casefold()
    hits = []
    for number, line in enumerate(log.splitlines(), 1):
        if needle in line.casefold():
            if len(hits) == 8:
                return {"hits": hits, "more": True}
            hits.append({"line": number, "text": line[:500], "truncated": len(line) > 500})
    return {"hits": hits, "more": False}
