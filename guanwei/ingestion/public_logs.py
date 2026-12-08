"""Import versioned public log corpora for local diagnosis and offline evaluation."""
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path, PurePosixPath
from tempfile import NamedTemporaryFile
from urllib.request import Request, urlopen
from xml.etree import ElementTree
from zipfile import ZipFile

from guanwei.config import PUBLIC_LOGS
from guanwei.interfaces.ci_examples import clean
from guanwei.retrieval.ci_ranker import ANSI, candidates


LOGCHUNKS_RECORD = "https://zenodo.org/records/3632351"
LOGCHUNKS_URL = LOGCHUNKS_RECORD + "/files/LogChunks.zip?download=1"
LOGCHUNKS_SHA = "fa2e3d10fc700cfe06b92b286741666a6389b46548356da9f0679c0d89be7fa8"
LOGHUB_REV = "dd61d0952749ee7963bde24220d1be5ede023033"
LOGHUB_BASE = f"https://raw.githubusercontent.com/logpai/loghub/{LOGHUB_REV}"
LOGHUB_LICENSE_SHA = "9ffa6ae259833cdc6e7ed8a0219fec72ef6455fb457b3c44096cb1ac1f0696d4"
LOGHUB_SAMPLES = (
    ("HDFS", "7c967000980c086ed55fa6544ba4f05fe66d44622795e890c68caf8bbb635035",
     74, 82, "HDFS 数据块读取", "哪些数据块在提供读取服务时出现异常？日志能确定原因吗？"),
    ("Zookeeper", "e40e0af5ef9eb6e4097200f260b9d1f626b3676f861a432e87977242e75543d8",
     545, 553, "ZooKeeper 会话过期", "会话 0x24ede63a01b003b 是怎么结束的？请给出时间和证据。"),
    ("Apache", "c7efa3eb686e3a96bd2f8f4457b2a7887e9cf2f3649327f1b4e87af841363ce8",
     1, 12, "Apache 工作进程报错", "哪个组件反复报错？日志能判断后端服务是否宕机吗？"),
)


def fetch(path, url, digest):
    """Verify both cached and newly downloaded bytes before using them."""
    if path.is_file() and sha256(path.read_bytes()).hexdigest() == digest:
        return
    req = Request(url, headers={"User-Agent": "Guanwei-log-datasets/1.0"})
    with urlopen(req, timeout=60) as response:
        data = response.read(30_000_001)
    if len(data) > 30_000_000 or sha256(data).hexdigest() != digest:
        raise ValueError(f"下载大小或 SHA-256 校验失败：{path.name}")
    write_atomic(path, data)


def write_atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as file:
        tmp = Path(file.name)
    try:
        tmp.write_bytes(data)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def example(title, question, source, url, lines, first, last, *, ci=False):
    if not 1 <= first <= last <= len(lines):
        raise ValueError(f"示例超出文件行号范围：{source}")
    return {"title": title, "question": question, "source": source, "source_url": url, "ci": ci,
            "first_line": first, "last_line": last, "log": "\n".join(lines[first - 1:last])}


def chunk_span(raw, chunk):
    """Locate a unique, contiguous author-annotated chunk in the original log."""
    # Some upstream XML chunks omit ESC, '<' and '&', and trailing whitespace.
    # Project only the log, retaining the label's text and every line boundary.
    text = "\n".join(line.rstrip() for line in raw.splitlines())
    needle = "\n".join(line.rstrip() for line in chunk.splitlines()).strip("\n")
    if not needle.strip():
        raise ValueError("人工标注为空")
    for omitted in ("", "\x1b", "\x1b<", "\x1b&", "\x1b<&"):
        view = text.translate(str.maketrans("", "", omitted)) if omitted else text
        start = view.find(needle)
        if start >= 0:
            if view.find(needle, start + 1) >= 0:
                break
            first = view.count("\n", 0, start) + 1
            return first, first + needle.count("\n")
    raise ValueError("人工标注无法唯一对应到连续的原日志行")


def python_cases(archive):
    prefix = "LogChunks/logs/"
    paths = {p.removeprefix(prefix) for p in archive.namelist()
             if p.startswith(prefix + "Python/") and p.endswith(".log")}
    cases = []
    for name in sorted(archive.namelist()):
        if not (name.startswith("LogChunks/build-failure-reason/Python/") and name.endswith(".xml")):
            continue
        for record in ElementTree.fromstring(archive.read(name)).findall("Example"):
            member = record.findtext("Log")
            if member not in paths:
                raise ValueError(f"重复或未知的 LogChunks 日志：{member}")
            paths.remove(member)
            raw = archive.read(prefix + member).decode("utf-8")
            try:
                first, last = chunk_span(raw, record.findtext("Chunk") or "")
            except ValueError as exc:
                raise ValueError(f"{member}：{exc}") from exc
            path = PurePosixPath(member)
            steps = [{"step_name": "Travis CI", "log": raw}]
            log, _ = clean(steps)
            # The agent prepends a STEP header. Blank lines are not ranking candidates.
            evidence = [n for n, _ in candidates(log.splitlines()) if first + 1 <= n <= last + 1]
            if not evidence:
                raise ValueError(f"标注片段没有可检索的文本：{member}")
            cases.append({"id": int(path.stem), "repo": path.parts[1].replace("@", "/"),
                          "split": "test", "steps": steps, "evidence": evidence,
                          "source_member": member, "source_chunk_lines": [first, last]})
    if paths or not cases:
        raise ValueError("Python 原始日志与人工标注未完全对齐")
    return sorted(cases, key=lambda case: case["id"])


def prepare(root=PUBLIC_LOGS):
    archive_path = root / "LogChunks.zip"
    fetch(archive_path, LOGCHUNKS_URL, LOGCHUNKS_SHA)
    with ZipFile(archive_path) as archive:
        languages = Counter(p.split("/")[2] for p in archive.namelist()
                            if p.startswith("LogChunks/logs/") and p.endswith(".log"))
        cases = python_cases(archive)
    demo = next(c for c in cases if c["id"] == 562395304)
    examples = [example("scikit-learn 构建依赖", "这个构建在哪一步失败？请引用日志里的包名和版本。",
                        "LogChunks · " + demo["source_member"], LOGCHUNKS_RECORD,
                        [ANSI.sub("", line) for line in demo["steps"][0]["log"].splitlines()],
                        1471, 1483, ci=True)]

    fetch(root / "loghub" / "LICENSE", LOGHUB_BASE + "/LICENSE", LOGHUB_LICENSE_SHA)
    sizes = {}
    for name, digest, first, last, title, question in LOGHUB_SAMPLES:
        filename = f"{name}_2k.log"
        path = root / "loghub" / filename
        fetch(path, f"{LOGHUB_BASE}/{name}/{filename}", digest)
        lines = path.read_text(encoding="utf-8").splitlines()
        sizes[name] = len(lines)
        source_url = f"https://github.com/logpai/loghub/blob/{LOGHUB_REV}/{name}/{filename}#L{first}-L{last}"
        examples.append(example(title, question, "Loghub · " + filename, source_url, lines, first, last))

    def save_json(filename, value):
        write_atomic(root / filename, json.dumps(value, ensure_ascii=False, indent=2).encode("utf-8"))

    notice = ("LogChunks v1.0.0 — Carolin Brandt, Annibale Panichella, Moritz Beller.\n"
              f"{LOGCHUNKS_RECORD}\nCC BY 4.0: https://creativecommons.org/licenses/by/4.0/\n"
              "Derived files map the Python subset's XML chunks to log lines and excerpt one build.\n\n"
              f"Loghub revision {LOGHUB_REV}. The demo excerpts the 2k samples.\n"
              + (root / "loghub" / "LICENSE").read_text(encoding="utf-8"))
    write_atomic(root / "NOTICE.txt", notice.encode("utf-8"))
    save_json("logchunks-python.json", cases)
    save_json("examples.json", examples)
    return {"LogChunks": {"logs": languages.total(), "languages": len(languages),
                          "python_cases": len(cases)}, "Loghub_lines": sizes}


if __name__ == "__main__":
    print(json.dumps(prepare(), ensure_ascii=False, indent=2))
