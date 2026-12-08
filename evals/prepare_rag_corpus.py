"""Materialize the pinned documentation corpus for the local RAG benchmark."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import html
import json
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from urllib.parse import quote
from urllib.request import Request, urlopen

from guanwei.ingestion.documents import chunks, sections


PROJECT = Path(__file__).resolve().parents[1]
ROOT = PROJECT / ".cache" / "rag_eval"
LOCK = Path(__file__).with_name("rag_corpus_lock.json")


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file() and path.read_bytes() == data:
        return
    with NamedTemporaryFile(dir=path.parent, delete=False) as output:
        output.write(data)
        temp = Path(output.name)
    try:
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def download(item, repositories, offline):
    repo, path = item["repo"], item["path"]
    cached = ROOT / "raw" / repo / path
    if cached.is_file() and sha256(cached.read_bytes()).hexdigest() == item["sha256"]:
        return cached
    if offline:
        raise ValueError(f"Missing or modified pinned input: {repo}/{path}")
    revision = repositories[repo]["revision"]
    url = f"https://raw.githubusercontent.com/{repo}/{revision}/{quote(path)}"
    request = Request(url, headers={"User-Agent": "Guanwei-offline-corpus/1"})
    with urlopen(request, timeout=60) as response:
        raw = response.read(4_000_001)
    if len(raw) > 4_000_000 or sha256(raw).hexdigest() != item["sha256"]:
        raise ValueError(f"Pinned input checksum failed: {repo}/{path}")
    write(cached, raw)
    return cached


def markdown(text):
    """Remove translation comments / site templates while preserving runnable examples."""
    text = re.sub(r"\A---\n.*?\n---(?:\n|$)", "", text, flags=re.S)
    text = re.sub(r"<!--.*?-->", "", text, flags=re.S)
    for name, heading in {"prerequisites": "准备工作", "whatsnext": "后续阅读", "cleanup": "清理环境"}.items():
        text = text.replace('{{% heading "' + name + '" %}}', heading)
    text = re.sub(r'\{\{[<%][^\n{}]*?text="([^"]+)"[^\n{}]*?[>%]\}\}', r"\1", text)
    text = re.sub(r"\{\{[<%].*?[>%]\}\}", "", text, flags=re.S)
    text = re.sub(r"(?m)^[ \t]*\{\*.*?\*\}[ \t]*$", "", text)
    text = re.sub(r"(?m)^[ \t]*(?:///[\w| ：:.-]*|@examples|@return|@history)[ \t]*$", "", text)
    text = re.sub(r"!\[[^\]]*\]\([^\n)]*\)", "", text)
    text = re.sub(r"\[([^\]\n]+)\]\([^\s()]+(?:\s+[^\n)]*)?\)", r"\1", text)
    text = re.sub(r"</?(?:span|a|abbr|strong|small|div|img|figure|picture|source)\b[^>]*>", "", text, flags=re.I)
    text = re.sub(r"(?m)\s*\{\s*#[\w-]+\s*\}[ \t]*$", "", text)
    # The production splitter treats any line starting '# ' as a heading, even in code.
    result = []
    in_code = False
    for line in text.splitlines():
        if line.lstrip().startswith(("```", "~~~")):
            in_code = not in_code
        if in_code and re.match(r"^#{1,6} ", line):
            line = "    " + line
        result.append(line.rstrip())
    return "\n".join(result)


def postgresql(text, identifiers):
    """Extract complete named DocBook sections from the upstream PostgreSQL manual."""
    result = []
    for identifier in identifiers:
        match = re.search(rf'<(sect[1-5]) id="{re.escape(identifier)}">(.*?)</\1>', text, re.S)
        if not match:
            raise ValueError(f"PostgreSQL section not found: {identifier}")
        section = re.sub(r"<(?:indexterm|table)\b[^>]*>.*?</(?:indexterm|table)>", "", match[2], flags=re.S)
        section = re.sub(r"<title>(.*?)</title>", r"\n## \1\n", section, flags=re.S)
        section = re.sub(r"</(?:para|programlisting|listitem)>", "\n\n", section)
        section = re.sub(r"<xref\s+linkend=\"([^\"]+)\"\s*/?>", r"\1", section)
        section = re.sub(r"<[^>]+>", "", section)
        section = html.unescape(section).replace("&nbsp;", " ")
        result.extend(re.sub(r"\s+", " ", para).strip() for para in re.split(r"\n\s*\n|(?=\n## )", section))
    return "\n\n".join(p for p in result if p)


def render(item, raw):
    text = raw.decode("utf-8-sig").replace("\r\n", "\n")
    if item.get("docbook_sections"):
        text = postgresql(text, item["docbook_sections"])
    if item.get("rst_examples"):
        # Only the worked examples, not the entire API object index.
        text = text.split("\nAPI\n---", 1)[0]
        text = re.sub(r"(?m)^\.\. (?:module|versionadded)::[^\n]*(?:\n   :synopsis:[^\n]*)?\n", "", text)
        text = re.sub(r":\w+:`[!~]?([^`]+)`", r"`\1`", text)
        text = re.sub(r"(?m)^([^ \n][^\n]*)\n(?:={3,}|-{3,}|\^{3,})$", r"## \1", text)
        text = re.sub(r"(?m)^-{3,}$", "", text)
    # GitHub builds the visible AUTOTITLE link labels when publishing; keep
    # the meaningful destination instead of indexing the placeholder token.
    text = re.sub(r"\[AUTOTITLE\]\(([^ )]+)\)", lambda m: m[1].rsplit("/", 1)[-1].replace("-", " "), text)
    text = markdown(text)
    # Keep selected full sections in long reference manuals (e.g. PgBouncer settings).
    if headings := item.get("headings"):
        if stop := item.get("stop_at"):
            if stop not in text:
                raise ValueError(f"Missing reference section boundary in {item['path']}")
            text = text.split(stop, 1)[0]
        pieces = re.split(r"(?m)(?=^#{1,6} )", text)
        selected = [p for p in pieces if p.split("\n", 1)[0].lstrip("# ").strip() in headings]
        if len(selected) != len(headings):
            raise ValueError(f"Missing or ambiguous headings in {item['path']}")
        text = "\n\n".join(selected)
    # Strip navigation-only sections and fold bare parent headings into the next
    # heading so the production chunker indexes text rather than isolated titles.
    blocks, parents = [], []
    for part in re.split(r"(?m)(?=^#{1,6} )", text):
        part = part.strip()
        if not part:
            continue
        first, _, body = part.partition("\n")
        if first.startswith("#"):
            title = first.lstrip("# ").strip()
            if not body.strip():
                parents.append(title)
                continue
            first = "## " + " / ".join([*parents, title])
            parents.clear()
            part = first + "\n\n" + body.strip()
        blocks.append(part)
    return (re.sub(r"\n{3,}", "\n\n", "\n\n".join(blocks)).strip() + "\n").encode()


def prepare(offline=False):
    config = json.loads(LOCK.read_bytes())
    corpus = ROOT / "corpus"
    repo_info = config["repositories"]
    remote = [*config["documents"], *config["licenses"]]
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda item: download(item, repo_info, offline), remote))
    documents = []
    for item in config["documents"]:
        raw = ROOT / "raw" / item["repo"] / item["path"]
        target = corpus / item["target"]
        write(target, render(item, raw.read_bytes()))
        repo = repo_info[item["repo"]]
        documents.append(dict(source=item["target"], upstream=item["repo"], revision=repo["revision"],
                              url=f"https://github.com/{item['repo']}/blob/{repo['revision']}/{item['path']}",
                              license=repo["license"], sha256=sha256(target.read_bytes()).hexdigest()))
    for entry in config["local"]:
        data = (PROJECT / entry["path"]).read_text(encoding="utf-8-sig").encode()
        if sha256(data).hexdigest() != entry["sha256"]:
            raise ValueError(f"Project source changed: {entry['path']}")
        write(corpus / entry["target"], data)
        documents.append(dict(source=entry["target"], upstream="project", url=entry["path"],
                              license="Project-local documentation", sha256=entry["sha256"]))
    expected = {doc["source"] for doc in documents}
    for old_file in list(corpus.rglob("*")):
        if old_file.is_file() and old_file.relative_to(corpus).as_posix() not in expected:
            old_file.unlink()
    present = {p.relative_to(corpus).as_posix() for p in corpus.rglob("*") if p.is_file()}
    if present != expected:
        raise ValueError("Unlisted files in the evaluation corpus; use a clean corpus directory")
    for doc in documents:
        doc["chunks"] = sum(1 for _, body in sections(corpus / doc["source"]) for _ in chunks(body))
    for item in config["licenses"]:
        source = ROOT / "raw" / item["repo"] / item["path"]
        write(ROOT / "licenses" / (item["repo"].replace("/", "-") + ".txt"), source.read_bytes())
    manifest = {"version": 1, "repositories": repo_info, "documents": documents,
                "chunks": sum(doc["chunks"] for doc in documents), "source_lock_sha256": sha256(LOCK.read_bytes()).hexdigest(),
                "modifications": "Documentation extracts, site markup/links removed, heading nesting and project input line endings normalized to LF; original licenses apply."}
    if not 400 <= manifest["chunks"] <= 2500:
        raise ValueError(f"Corpus has {manifest['chunks']} chunks; expected 400 to 2500")
    write(ROOT / "corpus_manifest.json", (json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode())
    notice = ["# Corpus and golden evidence attribution", "",
              "Map a corpus document or a gold_sources source path to its origin below. "
              "Quoted evidence has the same terms as its source. Adapted Redis extracts are CC BY-SA 4.0. "
              "Full upstream notices are under licenses/. " + manifest["modifications"], ""]
    for doc in documents:
        repo = doc["upstream"]
        author = repo_info[repo]["authors"] if repo in repo_info else "Project authors"
        notice.append(f"- {doc['source']} — {author} — {doc['license']} — {doc['url']}")
    write(ROOT / "ATTRIBUTION.md", ("\n".join(notice) + "\n").encode())
    return manifest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline", action="store_true", help="Require the local checksum-verified upstream cache")
    summary = prepare(parser.parse_args().offline)
    print(f"{len(summary['documents'])} documents, {summary['chunks']} chunks")
