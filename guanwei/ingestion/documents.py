"""Local document extraction. Locations are one-based; DOCX has no stable pages."""
import re
from collections import Counter


def table_lines(rows):
    return [" | ".join(" ".join((v or "").split()) for v in row) for row in rows]


def pdf_pages(path):
    import pdfplumber
    with pdfplumber.open(path) as doc:
        pages = []
        for page in doc.pages:
            tables = page.find_tables()
            def outside(obj):
                return not any(x <= obj["x0"] < X and y <= obj["top"] < Y
                               for x, y, X, Y in (t.bbox for t in tables))
            lines = page.filter(outside).extract_text_lines(return_chars=False)
            blocks = [(l["top"], l["text"], l["top"] < page.height * .08
                       or l["bottom"] > page.height * .92) for l in lines]
            blocks += [(t.bbox[1], "\n".join(table_lines(t.extract())), False) for t in tables]
            pages.append(sorted(blocks))
    def key(s):
        return re.sub(r"\d+", "#", s.strip())
    counts = Counter(k for blocks in pages for k in {key(s) for _, s, edge in blocks if edge})
    for i, blocks in enumerate(pages, 1):
        yield f"第{i}页", "\n".join(s for _, s, edge in blocks
                                  if not (edge and counts[key(s)] >= max(2, len(pages)*.6)))


def sections(path):
    from pathlib import Path
    from guanwei.retrieval.source_router import validate_vector_ingest_source

    path = validate_vector_ingest_source(Path(path))
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        yield from pdf_pages(path)
        return
    if suffix == ".docx":
        from docx import Document
        from docx.table import Table
        lines = []
        for block in Document(path).iter_inner_content():
            if isinstance(block, Table):
                lines.extend(table_lines([[c.text for c in row.cells] for row in block.rows]))
            else:
                heading = block.style and block.style.name.startswith("Heading")
                lines.append(("# " if heading else "") + block.text)
        text = "\n".join(lines)
    else:
        text = path.read_text(encoding="utf-8-sig")
    for i, section in enumerate(filter(str.strip, re.split(r"(?m)(?=^#{1,6} )", text)), 1):
        yield f"第{i}节", section


def chunks(text, size=500, overlap=80):
    if not 0 <= overlap < size:
        raise ValueError("invalid overlap")
    text = re.sub(r"\n{3,}", "\n\n", text.replace("\x00", "")).strip()
    if not text:
        return
    # Preserve the section heading on continuation chunks (Contextual Chunking).
    first_line, sep, rest = text.partition("\n")
    heading = first_line.strip() if sep and re.match(r"^#{1,6}\s+\S", first_line) else ""
    prefix = (heading + "\n") if heading and len(heading) + 24 < size else ""
    body = rest.lstrip("\n") if prefix else text
    body_size = size - len(prefix) if prefix else size
    body_overlap = min(overlap, max(0, body_size - 1))

    def boundary(src, start, end, separators):
        if not separators:
            return end
        sep_tok = separators[0]
        pos = src.rfind(sep_tok, start + max(body_overlap, body_size // 2), end)
        return pos + len(sep_tok) if pos >= 0 else boundary(src, start, end, separators[1:])

    if not body:
        yield heading
        return
    start = 0
    while start < len(body):
        end = min(start + body_size, len(body))
        if end < len(body):
            end = boundary(body, start, end, ["\n\n", "\n", "。", ". ", "，", " "])
        if piece := body[start:end].strip():
            yield prefix + piece
        if end == len(body):
            break
        start = end - body_overlap
