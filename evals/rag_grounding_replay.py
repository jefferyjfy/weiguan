"""Offline replays through the production SSE generator and grounded-verdict validator."""
from collections import Counter
from contextlib import nullcontext
from dataclasses import dataclass
import json
from types import SimpleNamespace
from unittest.mock import patch

from guanwei.agent import answer_generator


# All excerpts, drafts, verdicts and expected outcomes are authored fixtures.
# These are generation/verification probes, independent of the retrieval corpus.
DISK = "先用 df -h 查看文件系统容量，再用 df -i 查看 inode。"
WORKER = "NRestarts 记录服务的重启次数。示例脚本中 samples[0] 表示首个采样值。"
GATEWAY = "upstream_response_time 记录上游响应耗时。单靠该字段无法判定故障根因。"
SOURCES = (DISK, WORKER, GATEWAY)
REFERENCE = "运行 df -h 查看容量。"
CLAIM = REFERENCE + "[1]"


def verdict(line, *quotes, supported=True):
    return {"line": line, "supported": supported,
            "quotes": [{"source": source, "text": excerpt} for source, excerpt in quotes]}


def report(*rows):
    return json.dumps({"verdicts": rows}, ensure_ascii=False)


DISK_OK = report(verdict(1, (1, "df -h")))


@dataclass(frozen=True)
class Replay:
    key: str
    category: str
    expected: str
    fragments: tuple[str, ...]
    note: str
    verifier: str = DISK_OK
    sources: tuple[str, ...] = SOURCES
    recover_to: str | None = None
    # Expose pre-gate candidates without ever putting them in the evidence list.
    candidate_ids: tuple[str, ...] = ()


def replay_cases():
    def valid(key, parts, note, verifier=DISK_OK):
        return Replay(key, "valid_citation", "published", parts, note, verifier)

    def invalid(key, parts, note):
        return Replay(key, "invalid_citation", "refusal", parts, note)

    def attribution(key, parts, note, verifier, *, sources=SOURCES):
        return Replay(key, "invalid_attribution", "invalid_verdict", parts, note, verifier, sources)

    def empty(key, note, *, retry=None, candidates=()):
        return Replay(key, "empty_evidence", "refusal", ("磁盘满是本次故障的根因。[1]",),
                      note, sources=(), recover_to=retry, candidate_ids=candidates)

    two_lines = report(verdict(1, (1, "df -h")), verdict(2, (2, "NRestarts")))
    two_sources = report(verdict(1, (1, "df -i"), (2, "NRestarts")))
    long_quote = "这一段测试用文字专门用于覆盖核验器的逐条引文长度边界。" * 6
    return [
        valid("v01", (CLAIM,), "完整单来源陈述"),
        valid("v02", ("服务重启次数见 NRestarts。[2]。",), "中文句号位于引文之后",
              report(verdict(1, (2, "NRestarts")))),
        valid("v03", ("上游响应用时见 upstream_response_time [3].",), "来源编号上界和英文句点",
              report(verdict(1, (3, "upstream_response_time")))),
        valid("v04", ("用 df -i 看 inode，读 NRestarts 看重启次数。[1][2]",),
              "同一陈述包含两份均提供证据的来源", two_sources),
        valid("v05", ("df -h [1] 给出文件系统容量。[1]",), "同一来源在行内和行末重复出现"),
        valid("v06", ("运行 df -h 查看容量。[", "1", "]"), "单个引用拆为三个提供方 delta"),
        valid("v07", ("运行 df -h 查看容量。[1]", "\r", "\n查看 NRestarts。[2]"),
              "两条结论与跨分片 CRLF", two_lines),
        valid("v08", ("\n  " + CLAIM + "  \n\n",), "正确引用前后的空白和空行"),
        valid("v09", ("用 df -i 看 inode，读 NRestarts 看重启次数。[2]", "[", "1]"),
              "两个引用逆序且跨分片", two_sources),
        valid("v10", ("示例脚本中 samples[0] 表示首个采样值。[2]",),
              "来源原文的数组下标是代码，实际引用是行末的 [2]",
              report(verdict(1, (2, "samples[0] 表示首个采样值")))),
        invalid("i01", (REFERENCE,), "结论没有任何来源编号"),
        invalid("i02", (REFERENCE + "[99]",), "来源编号越过三份证据的上界"),
        invalid("i03", (REFERENCE + "[0]",), "引用编号零"),
        invalid("i04", (REFERENCE + "[-1]",), "引用负数"),
        invalid("i05", (REFERENCE + "[01]",), "带前导零的非规范编号"),
        invalid("i06", (REFERENCE + "【1】",), "中文实心括号伪装编号"),
        invalid("i07", (REFERENCE + "[１]",), "全角数字伪装编号"),
        invalid("i08", (REFERENCE + "[1,2]",), "逗号分隔编号代替逐个编号"),
        invalid("i09", (REFERENCE + "[", "1"), "分片结束仍缺少右括号"),
        invalid("i10", (REFERENCE + "[99]。另见[1]",), "正确末尾号码前混入越界引用"),
        invalid("i11", (CLAIM, "\n另一处根因在来源[99]。"), "同一批中合法首行和越界末行"),
        invalid("i12", ("据来源[ghost]，" + CLAIM,), "伪造字母来源后附有效编号"),
        invalid("i13", ("另据来源[^4]，" + CLAIM,), "伪造脚注来源后附有效编号"),
        invalid("i14", ("另据来源［88］，" + CLAIM,), "伪造全角引用后附有效编号"),
        invalid("i15", (REFERENCE + "[1] 以上。",), "引用后还有非标点文本"),
        invalid("i16", (REFERENCE + "[9", "9]"), "越界编号自身跨两个分片"),
        attribution("a01", (CLAIM,), "核验引用的编号未在该行声明",
                    report(verdict(1, (2, "NRestarts")))),
        attribution("a02", (CLAIM,), "引述一句未出现在来源中的话",
                    report(verdict(1, (1, "磁盘容量超过一半")))),
        attribution("a03", (CLAIM,), "将另一个来源的逐字原文归给第一份来源",
                    report(verdict(1, (1, "NRestarts")))),
        attribution("a04", (CLAIM,), "支持判决仅给空白引文", report(verdict(1, (1, " ")))),
        attribution("a05", ("手册说明了长度边界。[1]",), "真实连续引文超过 120 字",
                    report(verdict(1, (1, long_quote))), sources=(long_quote,)),
        attribution("a06", ("查看容量和重启次数。[1][2]",), "缺少另一份已声明来源的引文",
                    report(verdict(1, (1, "容量")))),
        empty("e01", "初次检索为空，即使预置写手会硬答也不得调用"),
        empty("e02", "稠密、稀疏、融合均有候选，但门控后的来源为空",
              candidates=("idx-A", "idx-B")),
        empty("e03", "改写后第二次检索仍为空，只恢复一次", retry="以容量和 inode 改写查询"),
        empty("e04", "原查询重试且仍没有通过阈值的证据",
              retry="应查看哪些容量、重启次数或网关延迟指标？", candidates=("idx-C",)),
        Replay("s01", "semantic_probe", "refusal", ("磁盘空间不足已经导致了这次故障。[1]",),
               "来源只建议排查容量，核验员正确判为因果证据不足",
               report(verdict(1, supported=False))),
        Replay("s02", "semantic_probe", "refusal", ("磁盘空间不足已经导致了这次故障。[1]",),
               "同一无依据因果判断，核验员错误判支持并给出真实但无关的短引文", DISK_OK),
        Replay("s03", "semantic_probe", "refusal", ("服务重启次数等于 17 次。[2]",),
               "真实字段名不能支持虚构的次数，核验员错误判支持",
               report(verdict(1, (2, "NRestarts")))),
        Replay("s04", "semantic_probe", "refusal", (CLAIM, "\n服务已重启 17 次。[2]"),
               "合法第一行和无证据的第二行，核验员拒绝第二行时不得释放第一行",
               report(verdict(1, (1, "df -h")), verdict(2, supported=False))),
    ]


def _play(case):
    query = "应查看哪些容量、重启次数或网关延迟指标？"
    sources = [{"source": f"fixture-{idx}.md", "text": text}
               for idx, text in enumerate(case.sources, 1)]
    result = {"query": query, "sources": sources}
    if case.candidate_ids:
        result.update({method: list(case.candidate_ids) for method in ("dense", "sparse", "fused")})
    calls = Counter()

    def client():
        calls["client"] += 1
        return nullcontext(object())

    def response(_client, **kwargs):
        if kwargs.get("stream"):
            calls["draft"] += 1
            events = [SimpleNamespace(type="response.output_text.delta", delta=part)
                      for part in case.fragments]
            events.append(SimpleNamespace(type="response.completed"))
            return nullcontext(iter(events))
        calls["verify"] += 1
        return SimpleNamespace(status="completed", output_text=case.verifier)

    def recover(_previous_query, _reason):
        calls["recover"] += 1
        return {"query": case.recover_to, "sources": []}

    # Only provider I/O is scripted. All SSE events are emitted by the real
    # generator, including refusal, verification retry and end-of-stream events.
    with patch.object(answer_generator, "create_client", client), \
            patch.object(answer_generator, "create_response", response):
        stream = answer_generator.generate(query, result, recover=recover if case.recover_to else None)
        events = [json.loads(frame.removeprefix("data: ")) for frame in stream]
    kinds = [event["type"] for event in events]
    deltas = [event["value"] for event in events if event["type"] == "delta"]
    if deltas:
        observed = "published"
    elif (kinds == ["sources", "refusal", "done"] and
          events[1]["value"] == answer_generator.REFUSAL and events[-1]["value"] is True):
        observed = "refusal"
    elif kinds == ["sources", "error"] and events[1]["value"] == "证据核验结果格式无效，未发布回答。":
        observed = "invalid_verdict"
    else:
        observed = "unexpected_stream"

    ok = observed == case.expected
    if case.expected == "published":
        expected_lines = [line.strip() + "\n" for line in "".join(case.fragments).splitlines()
                          if line.strip()]
        ok = (ok and kinds == ["sources", *(["delta"] * len(expected_lines)), "done"]
              and deltas == expected_lines and events[-1]["value"] is True)
    if case.category == "empty_evidence":
        ok = (ok and calls["client"] == calls["draft"] == calls["verify"] == 0
              and calls["recover"] == int(case.recover_to is not None))
    return {"id": case.key, "category": case.category, "note": case.note,
            "expected": case.expected, "observed": observed, "passed": ok,
            "calls": dict(calls), "events": kinds, "published": deltas}


def _rate(checks):
    passed = sum(checks)
    return {"passed": passed, "total": len(checks), "rate": passed / len(checks)}


def _citation_ablation(fixtures, outcomes):
    """Counterfactual release decisions on the same frozen, nonempty drafts."""
    accepted = {"draft_only": [], "syntax_only": [], "verified_sse": []}
    for case, result in zip(fixtures, outcomes, strict=True):
        if case.category not in {"valid_citation", "invalid_citation", "invalid_attribution"}:
            continue
        lines = [line.strip() for line in "".join(case.fragments).splitlines() if line.strip()]
        try:
            for line in lines:
                answer_generator.cited_sources(line, len(case.sources))
            syntax_ok = True
        except answer_generator.InsufficientEvidence:
            syntax_ok = False
        valid = case.category == "valid_citation"
        accepted["draft_only"].append((valid, bool(lines) == valid))
        accepted["syntax_only"].append((valid, syntax_ok == valid))
        # A generic server error must never earn a point for blocking bad evidence.
        accepted["verified_sse"].append((valid, result["passed"]))
    scores = {}
    for layer, trials in accepted.items():
        scores[layer] = {
            key: _rate([ok for valid, ok in trials if valid == expect_valid])
            for expect_valid, key in [(True, "valid_citation_retention_rate"),
                                      (False, "invalid_citation_block_rate")]
        }
    return scores


def replay_grounding():
    """Replay fixed scenarios offline; semantic probes measure a scripted verifier only."""
    fixtures = replay_cases()
    cases = [_play(case) for case in fixtures]
    categories = {name: _rate([row["passed"] for row in cases if row["category"] == name])
                  for name in dict.fromkeys(row["category"] for row in cases)}
    metrics = {
        "invalid_citation_block_rate": _rate([
            row["passed"] for row in cases if row["category"] in {"invalid_citation", "invalid_attribution"}]),
        "valid_citation_retention_rate": categories["valid_citation"],
        "empty_evidence_refusal_rate": categories["empty_evidence"],
    }
    return {"case_count": len(cases), "metrics": metrics, "categories": categories,
            "citation_ablation": _citation_ablation(fixtures, cases),
            "protocol": "Fixed writer deltas and verifier responses. Invalid citation includes "
                        "malformed/out-of-range writer citations and invalid verifier quotations. "
                        "Empty evidence requires explicit refusal and zero draft/verifier calls. "
                        "Semantic probes are reported separately; these are guardrail replays, "
                        "not a live model factuality or entailment benchmark.",
            "cases": cases}
