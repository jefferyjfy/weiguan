"""Compare one held-out CI case. Add --live to send log data to OpenAI."""
import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time
from types import SimpleNamespace
from uuid import uuid4

from guanwei.agent.orchestrator import read_full_ci, run_agent
from guanwei.agent.prompts import CI_FULL_INSTRUCTIONS as DIRECT_INSTRUCTIONS
from guanwei.config import DB, DEFAULT_MODEL, MAX_OUTPUT_TOKENS, PROJECT_ROOT
from guanwei.models.client import create_client
from guanwei.interfaces.ci_examples import FIXTURES, clean
from guanwei.security.limits import model_context

ROOT = PROJECT_ROOT / ".cache" / "ci"
MAX_CHARS = 32_000
QUESTION = "这次 Python CI 为什么失败？请给出日志证据和下一步建议。"


def load_case(path: Path, case_id: int):
    if path.is_file():
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            row = db.execute(
                "SELECT repo,log FROM cases WHERE id=? AND split='test'", (case_id,)
            ).fetchone()
    else:
        cases = json.loads(FIXTURES.read_text(encoding="utf-8"))
        row = next(((case["repo"], clean(case["steps"])[0]) for case in cases
                    if case["id"] == case_id and case["split"] == "test"), None)
    if row is None:
        raise ValueError("指定案例不在测试集中。")
    repo, log = row
    if not log or not log.strip() or len(log) > MAX_CHARS:
        raise ValueError(f"日志为空或超过 {MAX_CHARS} 字符，已跳过两种方式，不截断日志。")
    return repo, log


def direct(client, model, log):
    return read_full_ci(client, model, QUESTION, log)


class Meter:
    def __init__(self, responses, stats):
        self.responses, self.stats = responses, stats

    def create(self, **kwargs):
        self.stats["calls"] += 1
        response = self.responses.create(**kwargs)
        usage = getattr(response, "usage", None)
        if usage is not None:
            self.stats["usage_calls"] += 1
            for field in ("input_tokens", "output_tokens", "total_tokens"):
                count = getattr(usage, field, None)
                if count is not None:
                    totals = self.stats["usage"]
                    totals[field] = totals.get(field, 0) + count
        return response


def measure(arm, model, log):
    stats = {"calls": 0, "usage_calls": 0, "usage": {}, "status": "failed"}
    started = time.perf_counter()
    try:
        with model_context(DB, "local", "eval.ci"), create_client() as client:
            counted = SimpleNamespace(responses=Meter(client.responses, stats))
            result = (direct(counted, model, log) if arm == "direct"
                      else run_agent(counted, model, QUESTION, log, ci=True))
        stats.update(result, status="completed")
    except Exception as exc:
        # API exception messages can contain sensitive request data.
        stats.update(error=type(exc).__name__, http_status=getattr(exc, "status_code", None))
    stats["elapsed_seconds"] = round(time.perf_counter() - started, 3)
    return stats


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--case", type=int, required=True)
    parser.add_argument("--live", action="store_true", help="发送原文和检索证据，可能产生费用")
    args = parser.parse_args(argv)
    try:
        repo, log = load_case(ROOT / "inputs.sqlite", args.case)
    except (sqlite3.Error, ValueError, OverflowError) as exc:
        parser.error(str(exc))
    model = os.getenv("OPENAI_MODEL") or DEFAULT_MODEL
    record = dict(case=args.case, repo=repo, split="test", chars=len(log),
                  sha256=hashlib.sha256(log.encode()).hexdigest(), model=model,
                  question=QUESTION, max_output_tokens_per_call=MAX_OUTPUT_TOKENS)
    if not args.live:
        print(json.dumps(dict(record, dry_run=True), ensure_ascii=False))
        return 0
    folder = ROOT / "comparisons"
    folder.mkdir(exist_ok=True, parents=True)
    path = folder / f"{args.case}-{uuid4().hex}.json"
    # Alternate order across cases to reduce systematic first-call timing bias.
    order = ("direct", "agent") if args.case % 2 == 0 else ("agent", "direct")
    record["order"] = order
    for arm in order:
        record[arm] = measure(arm, model, log)
        path.write_text(json.dumps(record, indent=2, ensure_ascii=False), encoding="utf-8")
    print(path)
    return int(any(record[arm]["status"] != "completed" for arm in order))


if __name__ == "__main__":
    raise SystemExit(main())
