"""Read only the log text as model input. Keep owner IDs and gold lines as metadata."""
from contextlib import closing
from dataclasses import dataclass
import json
from os.path import abspath
from pathlib import Path
import sqlite3

from guanwei.interfaces.ci_examples import clean
from guanwei.retrieval.ci_ranker import ANSI
from guanwei.security.redaction import redact


@dataclass(frozen=True)
class Case:
    case_id: int
    repo: str
    split: str
    log: str
    gold: frozenset[int]


def _owner(repo):
    if not isinstance(repo, str):
        raise ValueError("Missing repository owner or name")
    owner, _, name = repo.partition("/")
    if not owner.strip() or not name.strip():
        raise ValueError("Missing repository owner or name")
    return owner


def held_out_ids(records):
    """Validate the original split, including user fixtures with string case IDs."""
    ids, held_out = set(), set()
    owners = {"train": set(), "test": set()}
    for case_id, repo, split in records:
        if case_id in ids or split not in owners:
            raise ValueError("Duplicate ID or invalid split")
        ids.add(case_id)
        owners[split].add(repo.partition("/")[0])
        if split == "test":
            held_out.add(case_id)
    if owners["train"] & owners["test"]:
        raise ValueError("An owner appears in both the training and test splits")
    return held_out


def unique_json_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON key in labels")
    return result


def _case(case_id, repo, split, log, gold):
    _owner(repo)
    if type(case_id) is not int or not isinstance(log, str) or not isinstance(gold, list):
        raise ValueError("Invalid CI case or evidence")
    log = ANSI.sub("", log)
    lines = log.splitlines()
    if not gold or any(type(n) is not int or not 1 <= n <= len(lines)
                       or not lines[n - 1].strip() or lines[n - 1].startswith("STEP ") for n in gold):
        raise ValueError("Evidence must refer to nonempty candidate lines")
    # A multi-line secret may leave blank lines after redaction. Keep the original
    # gold denominator even when such a physical line becomes unrankable.
    safe_log = redact(log)
    if len(safe_log.splitlines()) != len(lines):
        raise ValueError("Redaction changed physical line numbering")
    return Case(case_id, repo, split, safe_log, frozenset(gold))


def database_cases(database: Path, labels_dir: Path, *, split=None):
    """Join external labels by ID. A fixed-split caller only uses its requested rows."""
    if split not in (None, "train", "test"):
        raise ValueError("Invalid requested split")
    uri = Path(abspath(database)).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("BEGIN")
        records = list(db.execute("SELECT id,repo,split FROM cases"))
        held_out_ids(records)
        sql = "SELECT id,repo,split,log FROM cases"
        if split is None:
            rows = list(db.execute(sql + " ORDER BY id"))
        else:
            rows = list(db.execute(sql + " WHERE split=? ORDER BY id", (split,)))
    known = {str(case_id) for case_id, _, _ in records}
    wanted = {str(row[0]) for row in rows}
    labels = {}
    for path in sorted(labels_dir.glob("*.json")):
        annotations = json.loads(path.read_bytes(), object_pairs_hook=unique_json_keys)
        if not isinstance(annotations, dict) or annotations.keys() - known:
            raise ValueError("Unexpected external label ID or format")
        for key in wanted.intersection(annotations):
            if key in labels:
                raise ValueError("Duplicate external label for case")
            annotation = annotations[key]
            if not isinstance(annotation, dict) or "lines" not in annotation:
                raise ValueError("Missing external line evidence")
            labels[key] = annotation["lines"]
    if not wanted or labels.keys() != wanted:
        raise ValueError("Missing cases or external labels")
    return [_case(*row, labels[str(row[0])]) for row in rows]


def source_cases(source: Path):
    """Load LogChunks in the importer format. Evidence already includes STEP offsets."""
    entries = json.loads(source.read_bytes(), object_pairs_hook=unique_json_keys)
    if not isinstance(entries, list) or not entries:
        raise ValueError("Expected a nonempty array of labelled CI cases")
    cases = []
    for i, entry in enumerate(entries):
        log, _ = clean(entry["steps"])
        cases.append(_case(entry["id"], entry["repo"], entry.get("split", ""), log, entry["evidence"]))
        entries[i] = None  # Release the original unredacted log as each case is converted.
    if len({case.case_id for case in cases}) != len(cases):
        raise ValueError("Duplicate case ID")
    return sorted(cases, key=lambda case: case.case_id)


def validate_folds(cases, folds, n_splits=5):
    """Every case must be scored once against training data from different owners."""
    all_indices = set(range(len(cases)))
    if len({case.case_id for case in cases}) != len(cases):
        raise ValueError("Duplicate case ID")
    owners = [_owner(case.repo) for case in cases]
    if n_splits < 2 or len(set(owners)) < n_splits:
        raise ValueError("Insufficient distinct owners for requested fold count")
    seen, verified = set(), []
    for train, test in folds:
        train, test = tuple(train), tuple(test)
        a, b = set(train), set(test)
        if (not a or not b or len(a) != len(train) or len(b) != len(test)
                or a & b or a | b != all_indices or seen & b):
            raise ValueError("Folds must partition the cases with unique test membership")
        if {owners[i] for i in a} & {owners[i] for i in b}:
            raise ValueError("An owner appears in both the training and test fold")
        seen.update(b)
        verified.append((train, test))
    if len(verified) != n_splits or seen != all_indices:
        raise ValueError("Incomplete fold coverage")
    return verified


def owner_folds(cases, n_splits=5):
    """Keep scikit-learn an offline-only dependency."""
    from sklearn.model_selection import GroupKFold

    groups = [_owner(case.repo) for case in cases]
    splitter = GroupKFold(n_splits=n_splits)
    return validate_folds(cases, splitter.split(groups, groups=groups), n_splits)
