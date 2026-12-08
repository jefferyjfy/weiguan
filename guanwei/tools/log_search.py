from guanwei.security.redaction import redact


EXCERPT_CHARS = 500
MAX_WINDOW_RADIUS = 20


class SearchArgumentError(ValueError):
    """Only static messages from argument validation may be returned to the model."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def read_log_window(log, center_line, radius=10):
    """Read at most 41 numbered physical lines from the supplied task log."""
    if type(center_line) is not int or type(radius) is not int:
        raise SearchArgumentError("invalid_type", "center_line and radius must be integers.")
    if not 0 <= radius <= MAX_WINDOW_RADIUS:
        raise SearchArgumentError("out_of_range", "radius must be between 0 and 20.")
    # Mask complete multiline secrets before selecting or truncating any lines.
    lines = redact(log).splitlines()
    if not 1 <= center_line <= len(lines):
        raise SearchArgumentError("out_of_range", "center_line must identify a line in this log.")
    start = max(1, center_line - radius)
    end = min(len(lines), center_line + radius)
    return {
        "start_line": start, "end_line": end, "total_lines": len(lines),
        "lines": [
            {"line": n, "text": text[:EXCERPT_CHARS], "truncated": len(text) > EXCERPT_CHARS}
            for n, text in enumerate(lines[start - 1:end], start)
        ],
    }


def excerpt_around(line, start, end):
    """Return original text around a match, spending spare space on context."""
    context_before = max(0, (EXCERPT_CHARS - (end - start)) // 2)
    left = max(0, min(start - context_before, len(line) - EXCERPT_CHARS))
    return line[left:left + EXCERPT_CHARS]


def _excerpt(line, folded_length, folded_start, folded_end):
    if len(line) <= EXCERPT_CHARS or folded_start == folded_end:
        return line[:EXCERPT_CHARS]

    start, end = folded_start, folded_end
    if len(line) != folded_length:
        # A character such as ß occupies two positions in the casefolded text.
        offset = 0
        for index, char in enumerate(line):
            next_offset = offset + len(char.casefold())
            if offset <= folded_start < next_offset:
                start = index
            if next_offset >= folded_end:
                end = index + 1
                break
            offset = next_offset

    return excerpt_around(line, start, end)


def search_logs(log, query):
    needle = query.casefold()
    hits = []
    for number, line in enumerate(log.splitlines(), 1):
        folded = line.casefold()
        start = folded.find(needle)
        if start < 0:
            continue
        if len(hits) == 8:
            return {"hits": hits, "more": True}
        text = _excerpt(line, len(folded), start, start + len(needle))
        hits.append({"line": number, "text": text, "truncated": len(text) < len(line)})
    return {"hits": hits, "more": False}
