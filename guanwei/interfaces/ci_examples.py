"""Synthetic CI fixtures shared by the demo interface and offline evaluation."""
import json
from functools import lru_cache
from pathlib import Path

from guanwei.retrieval.ci_ranker import ANSI

FIXTURES = Path(__file__).with_name("ci_examples.json")


def clean(steps):
    lines, headers = [], []
    for step in steps:
        headers.append(len(lines) + 1)
        lines.append("STEP " + step["step_name"])
        lines.extend(ANSI.sub("", line) for line in step["log"].splitlines())
    return "\n".join(lines) + "\n", headers


@lru_cache(maxsize=1)
def example_logs():
    cases = json.loads(FIXTURES.read_text(encoding="utf-8"))
    return {str(case["id"]): clean(case["steps"])[0] for case in cases if case["split"] == "test"}
