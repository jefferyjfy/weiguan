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


def chunks(text, size=320, overlap=48):
    if not 0 <= overlap < size:
        raise ValueError("invalid overlap")
    text = re.sub(r"\n{3,}", "\n\n", text.replace("\x00", "")).strip()
    def boundary(start, end, separators):
        if not separators:
            return end
        sep = separators[0]
        pos = text.rfind(sep, start + max(overlap, size // 2), end)
        return pos + len(sep) if pos >= 0 else boundary(start, end, separators[1:])
    start = 0
    while start < len(text):
        end = min(start + size, len(text))
        if end < len(text):
            end = boundary(start, end, ["\n\n", "\n", "。", ". ", "，", " "])
        if piece := text[start:end].strip():
            yield piece
        if end == len(text):
            break
        start = end - overlap
