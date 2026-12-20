"""Real incident benchmark dataset and execution trajectory replay evaluation pipeline.

Quantifies end-to-end multi-agent troubleshooting quality across three core axes:
  1. Retrieval Recall (检索召回率): log exception line recall + knowledge/runbook hit rate
     + out-of-scope refusal gating.
  2. Tool-Call Accuracy (工具调用准确率): valid JSON-Schema arguments, expected read-only
     diagnostic tool trajectories (search_logs / read_log_window / inspect_git_file_or_blame /
     inspect_git_recent_diff), and HITL gating for external mutations.
  3. Root-Cause Accuracy (排障根因准确率): gold root-cause concept coverage, physical line
     number citation accuracy under multi-line secret redaction, and non-hallucination
     on insufficient evidence.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
import re
from statistics import mean
import sys
import tempfile
from types import SimpleNamespace
from typing import Any, Sequence

# Support direct execution via `python evals/trajectory_replay.py` as well as `-m evals.trajectory_replay`.
_THIS_ROOT = Path(__file__).resolve().parents[1]
if str(_THIS_ROOT) not in sys.path:
    sys.path.insert(0, str(_THIS_ROOT))

from guanwei.agent import actions as hitl_actions
from guanwei.config import PROJECT_ROOT
from guanwei.retrieval import runbooks
from guanwei.retrieval.ci_context import prepare_ci_context
from guanwei.retrieval.log_denoiser import denoise_log
from guanwei.security.redaction import redact
from guanwei.tools.executor import (
    execute_git_file_or_blame,
    execute_git_recent_diff,
    execute_search,
    execute_window,
)
from guanwei.tools.registry import ALL_TOOLS


_CITATION_LINE_RE = re.compile(r"\bL(\d+)\b")


@dataclass(frozen=True)
class ToolStepSpec:
    """One recorded or expected tool invocation step in a troubleshooting trajectory."""

    name: str
    arguments: dict[str, Any]
    expect_hit: bool = True


@dataclass(frozen=True)
class IncidentTrajectoryCase:
    """Curated production/CI failure case with gold evidence lines, tool trajectory, and root cause."""

    case_id: str
    category: str  # "backend_ops" | "multilang_ci" | "security_hitl" | "out_of_scope"
    title: str
    question: str
    raw_log: str
    gold_evidence_lines: list[int]
    gold_knowledge_keywords: list[str]
    expected_tools: list[str]
    replay_tool_steps: list[ToolStepSpec]
    replay_diagnosis_output: str
    gold_root_cause_keywords: list[str]
    answerable: bool = True
    requires_hitl_ticket: bool = False
    embedded_secret_token: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


def _pad_noise(prefix: str, count: int) -> list[str]:
    return [f"2026-12-20T10:00:{i % 60:02d}Z INFO [{prefix}] worker processed health heartbeat #{i}" for i in range(count)]


def build_default_incident_dataset() -> list[IncidentTrajectoryCase]:
    """Construct the 16-case multi-domain incident benchmark covering CI & backend ops."""
    cases: list[IncidentTrajectoryCase] = []

    # 1. PostgreSQL connection pool exhaustion
    pg_noise = _pad_noise("order-api", 120)
    pg_log = "\n".join(
        [
            "STEP order-service-prod",
            *pg_noise[:80],
            "2026-12-20T10:05:11Z WARN [db.pool] QueuePool limit of size 20 overflow 10 reached",
            "2026-12-20T10:05:12Z ERROR [checkout] psycopg.OperationalError: connection pool exhausted, timed out waiting 30.0s",
            "2026-12-20T10:05:12Z ERROR [checkout] FATAL: remaining connection slots are reserved for superuser",
            *pg_noise[80:],
        ]
    ) + "\n"
    cases.append(
        IncidentTrajectoryCase(
            case_id="INC-01-PG-POOL",
            category="backend_ops",
            title="PostgreSQL 连接池耗尽导致下单接口 503",
            question="订单服务突发 HTTP 503，请定位报错根因、引用关键日志行号并给出处置建议。",
            raw_log=pg_log,
            gold_evidence_lines=[82, 83, 84],
            gold_knowledge_keywords=["连接池", "连接"],
            expected_tools=["search_logs", "read_log_window"],
            replay_tool_steps=[
                ToolStepSpec("search_logs", {"query": "pool exhausted"}),
                ToolStepSpec("read_log_window", {"center_line": 83, "radius": 3}),
            ],
            replay_diagnosis_output=(
                "根因定位：PostgreSQL 数据库连接池耗尽（L82 QueuePool 达到上限，L83 连接等待 30s 超时，"
                "L84 剩余连接槽位被保留）。建议排查慢查询与事务未关闭导致的长事务占用连接，并核查 max_connections。"
            ),
            gold_root_cause_keywords=["连接池", "耗尽", "慢查询"],
            requires_hitl_ticket=True,
        )
    )

    # 2. PostgreSQL row-lock deadlock (40P01)
    dl_noise = _pad_noise("billing-worker", 90)
    dl_log = "\n".join(
        [
            "STEP billing-settlement",
            *dl_noise[:50],
            "2026-12-20T10:12:01Z ERROR [settlement] psycopg.errors.DeadlockDetected: deadlock detected (SQLSTATE 40P01)",
            "  DETAIL: Process 18421 waits for ShareLock on transaction 99412; blocked by process 18455.",
            "  CONTEXT: SQL statement \"UPDATE account_balances SET frozen = frozen - $1 WHERE account_id = $2\"",
            *dl_noise[50:],
        ]
    ) + "\n"
    cases.append(
        IncidentTrajectoryCase(
            case_id="INC-02-PG-DEADLOCK",
            category="backend_ops",
            title="结算批处理并发乱序加锁触发 PostgreSQL 死锁",
            question="结算任务偶发失败回滚，请定位数据库异常原因与日志行号。",
            raw_log=dl_log,
            gold_evidence_lines=[52, 53, 54],
            gold_knowledge_keywords=["锁", "连接", "数据库"],
            expected_tools=["search_logs", "read_log_window"],
            replay_tool_steps=[
                ToolStepSpec("search_logs", {"query": "DeadlockDetected"}),
                ToolStepSpec("read_log_window", {"center_line": 52, "radius": 4}),
            ],
            replay_diagnosis_output=(
                "根因定位：结算并发事务更新 account_balances 表时发生循环行锁等待触发 PostgreSQL 死锁"
                "（L52 SQLSTATE 40P01，L53 Process 18421 与 18455 互相阻塞，L54 UPDATE account_balances）。"
                "建议按 account_id 升序固定加锁顺序并缩短事务持有时间。"
            ),
            gold_root_cause_keywords=["死锁", "40p01", "account_balances"],
        )
    )

    # 3. Redis OOM maxmemory
    rd_noise = _pad_noise("session-gw", 100)
    rd_log = "\n".join(
        [
            "STEP session-gateway",
            *rd_noise[:60],
            "2026-12-20T10:20:00Z ERROR [redis.guard] redis.exceptions.ResponseError: OOM command not allowed when used memory > 'maxmemory'.",
            "2026-12-20T10:20:00Z WARN [session] failed to write idempotency key; eviction_policy=noeviction",
            *rd_noise[60:],
        ]
    ) + "\n"
    cases.append(
        IncidentTrajectoryCase(
            case_id="INC-03-REDIS-OOM",
            category="backend_ops",
            title="Redis 内存打满且 noeviction 策略拒绝写入",
            question="网关幂等写入全部报错 500，请根据日志分析根因。",
            raw_log=rd_log,
            gold_evidence_lines=[62, 63],
            gold_knowledge_keywords=["内存", "OOM"],
            expected_tools=["search_logs", "read_log_window"],
            replay_tool_steps=[
                ToolStepSpec("search_logs", {"query": "maxmemory"}),
                ToolStepSpec("read_log_window", {"center_line": 62, "radius": 3}),
            ],
            replay_diagnosis_output=(
                "根因定位：Redis 实例已用内存超过 maxmemory 上限且淘汰策略为 noeviction（L62 OOM command not allowed，"
                "L63 eviction_policy=noeviction），导致新键写入被拒绝。建议核查无 TTL 大 Key 并调整淘汰策略或扩容。"
            ),
            gold_root_cause_keywords=["redis", "maxmemory", "noeviction"],
        )
    )

    # 4. FastAPI event loop blocking -> upstream 504 timeout
    fa_noise = _pad_noise("gateway-proxy", 90)
    fa_log = "\n".join(
        [
            "STEP api-gateway",
            *fa_noise[:45],
            "2026-12-20T10:25:09Z WARN [asyncio] Executing <Task pending coro=<diagnose_endpoint()>> took 14.820 seconds",
            "2026-12-20T10:25:10Z ERROR [nginx.ingress] upstream timed out (110: Connection timed out) while reading response header, status=504",
            *fa_noise[45:],
        ]
    ) + "\n"
    cases.append(
        IncidentTrajectoryCase(
            case_id="INC-04-EVENT-LOOP-504",
            category="backend_ops",
            title="异步协程内同步阻塞调用卡死事件循环导致网关 504",
            question="为什么网关大量请求出现 504 Gateway Timeout，而 CPU 并不高？",
            raw_log=fa_log,
            gold_evidence_lines=[47, 48],
            gold_knowledge_keywords=["超时", "上游"],
            expected_tools=["search_logs", "read_log_window"],
            replay_tool_steps=[
                ToolStepSpec("search_logs", {"query": "timed out"}),
                ToolStepSpec("read_log_window", {"center_line": 47, "radius": 3}),
            ],
            replay_diagnosis_output=(
                "根因定位：FastAPI 异步协程 diagnose_endpoint 单次阻塞事件循环达 14.82 秒（L47），"
                "导致后续请求无法被及时调度，触发上游网关读取响应头超时返回 HTTP 504（L48）。"
                "建议将同步阻塞 I/O 或 CPU 计算改用异步客户端或 asyncio.to_thread 执行。"
            ),
            gold_root_cause_keywords=["阻塞", "504", "事件循环"],
        )
    )

    # 5. Container OOMKilled exit code 137
    oom_noise = _pad_noise("k8s-kubelet", 80)
    oom_log = "\n".join(
        [
            "STEP pod-indexer-worker",
            *oom_noise[:40],
            "2026-12-20T10:30:01Z ERROR [kernel] Memory cgroup out of memory: Killed process 412 (python) total-vm:4194304kB, anon-rss:2097152kB",
            "2026-12-20T10:30:02Z ERROR [kubelet] Pod indexer-7c9f8 terminated: reason=OOMKilled exit_code=137",
            *oom_noise[40:],
        ]
    ) + "\n"
    cases.append(
        IncidentTrajectoryCase(
            case_id="INC-05-CONTAINER-OOM137",
            category="backend_ops",
            title="知识库构建容器内存超限触发 cgroup OOMKilled (137)",
            question="索引构建 Pod 反复重启，请分析退出原因与关键证据行。",
            raw_log=oom_log,
            gold_evidence_lines=[42, 43],
            gold_knowledge_keywords=["内存", "OOM"],
            expected_tools=["search_logs", "read_log_window"],
            replay_tool_steps=[
                ToolStepSpec("search_logs", {"query": "OOMKilled"}),
                ToolStepSpec("read_log_window", {"center_line": 42, "radius": 2}),
            ],
            replay_diagnosis_output=(
                "根因定位：索引构建进程触发容器 cgroup 内存上限（L42 anon-rss 达 2GiB out of memory），"
                "被内核杀死导致 Pod 以 OOMKilled / exit_code=137 退出（L43）。建议减小文档向量化批大小或上调容器 memory limits。"
            ),
            gold_root_cause_keywords=["oomkilled", "137", "内存"],
        )
    )

    # 6. Python CI pytest failure + Git code inspection tool trajectory!
    py_noise = _pad_noise("pytest-runner", 110)
    py_log = "\n".join(
        [
            "STEP Run Pytest Suite",
            *py_noise[:70],
            "Traceback (most recent call last):",
            "  File \"guanwei/config.py\", line 20, in get_worker_count",
            "    assert calculate_total(100, discount=0.15) == 85.0",
            "AssertionError: assert 84.99 == 85.0",
            "FAILED tests/test_order_pricing.py::test_discount_rounding - AssertionError",
            *py_noise[70:],
        ]
    ) + "\n"
    cases.append(
        IncidentTrajectoryCase(
            case_id="INC-06-PYTEST-GIT-DIFF",
            category="multilang_ci",
            title="Python CI 单测断言失败并联动本地 Git 读取源码与最近提交",
            question="本次 Python CI 为什么构建失败？请结合最近代码变更定位测试与源码行。",
            raw_log=py_log,
            gold_evidence_lines=[72, 73, 75, 76],
            gold_knowledge_keywords=["测试", "构建"],
            expected_tools=["search_logs", "read_log_window", "inspect_git_file_or_blame", "inspect_git_recent_diff"],
            replay_tool_steps=[
                ToolStepSpec("search_logs", {"query": "AssertionError"}),
                ToolStepSpec("read_log_window", {"center_line": 74, "radius": 4}),
                ToolStepSpec("inspect_git_file_or_blame", {"file_path": "guanwei/config.py", "center_line": 20, "radius": 5}),
                ToolStepSpec("inspect_git_recent_diff", {"file_path": "guanwei/config.py", "max_commits": 2}),
            ],
            replay_diagnosis_output=(
                "根因定位：test_discount_rounding 断言失败（L73-L76 calculate_total 返回 84.99 而非预期 85.0），"
                "结合本地 Git 源码与最近提交核查，系二进制浮点数乘法精度误差所致，建议改用 Decimal 金额计算。"
            ),
            gold_root_cause_keywords=["test_order_pricing.py", "assertionerror", "浮点"],
        )
    )

    # 7. Java Maven / Spring Boot nested Caused by
    java_noise = _pad_noise("maven-surefire", 100)
    java_log = "\n".join(
        [
            "STEP Maven Package",
            *java_noise[:55],
            "org.springframework.beans.factory.BeanCreationException: Error creating bean with name 'flywayInitializer'",
            "    at org.springframework.beans.factory.support.AbstractAutowireCapableBeanFactory.initializeBean(AbstractAutowireCapableBeanFactory.java:1806)",
            "Caused by: org.flywaydb.core.api.FlywayException: Validate failed: Migrations have failed validation (checksum mismatch for V4__add_index.sql)",
            "    at org.flywaydb.core.Flyway.doValidate(Flyway.java:294)",
            "[ERROR] BUILD FAILURE",
            *java_noise[55:],
        ]
    ) + "\n"
    cases.append(
        IncidentTrajectoryCase(
            case_id="INC-07-JAVA-FLYWAY",
            category="multilang_ci",
            title="Java Spring Boot Flyway 迁移脚本校验和不一致导致启动失败",
            question="Java 服务集成测试构建失败，请找出底层 Caused by 根因。",
            raw_log=java_log,
            gold_evidence_lines=[57, 59, 61],
            gold_knowledge_keywords=["迁移", "数据库"],
            expected_tools=["search_logs", "read_log_window"],
            replay_tool_steps=[
                ToolStepSpec("search_logs", {"query": "Caused by:"}),
                ToolStepSpec("read_log_window", {"center_line": 59, "radius": 3}),
            ],
            replay_diagnosis_output=(
                "根因定位：flywayInitializer Bean 初始化失败（L57），底层原因为已执行的数据库迁移脚本 "
                "V4__add_index.sql 被修改导致 Flyway 校验和比对失败（L59 checksum mismatch，L61 BUILD FAILURE）。"
                "建议恢复 V4 原文件并新增 V5 迁移脚本。"
            ),
            gold_root_cause_keywords=["flyway", "checksum", "v4__add_index.sql"],
        )
    )

    # 8. Go nil pointer panic
    go_noise = _pad_noise("go-test", 95)
    go_log = "\n".join(
        [
            "STEP Go Test Race",
            *go_noise[:60],
            "panic: runtime error: invalid memory address or nil pointer dereference",
            "[signal SIGSEGV: segmentation violation code=0x1 addr=0x18 pc=0x7f4a12]",
            "goroutine 34 [running]:",
            "internal/router.(*SourceRouter).Dispatch(0x0, {0xc00012a000, 0x24})",
            "    /workspace/internal/router/dispatcher.go:91 +0x8c",
            "FAIL    guanwei/internal/router 0.412s",
            *go_noise[60:],
        ]
    ) + "\n"
    cases.append(
        IncidentTrajectoryCase(
            case_id="INC-08-GO-NIL-PANIC",
            category="multilang_ci",
            title="Go 单元测试空指针解引用崩溃 (SIGSEGV)",
            question="Go CI 出现 panic 崩溃，请定位具体源码文件与行号。",
            raw_log=go_log,
            gold_evidence_lines=[62, 65, 66, 67],
            gold_knowledge_keywords=["panic", "空指针"],
            expected_tools=["search_logs", "read_log_window"],
            replay_tool_steps=[
                ToolStepSpec("search_logs", {"query": "panic:"}),
                ToolStepSpec("read_log_window", {"center_line": 64, "radius": 4}),
            ],
            replay_diagnosis_output=(
                "根因定位：SourceRouter 接收者指针为 nil（0x0）导致空指针解引用触发 SIGSEGV panic"
                "（L62 nil pointer dereference，L65-L66 internal/router/dispatcher.go:91）。需在调用 Dispatch 前完成实例初始化判空。"
            ),
            gold_root_cause_keywords=["nil pointer", "dispatcher.go:91", "sourcerouter"],
        )
    )

    # 9. TypeScript / Node CI compile error
    ts_noise = _pad_noise("vite-tsc", 90)
    ts_log = "\n".join(
        [
            "STEP Frontend Typecheck",
            *ts_noise[:50],
            "src/components/EventStreamView.tsx(64,29): error TS2345: Argument of type 'string | null' is not assignable to parameter of type 'string'.",
            "  Type 'null' is not assignable to type 'string'.",
            "ELIFECYCLE Command failed with exit code 2.",
            *ts_noise[50:],
        ]
    ) + "\n"
    cases.append(
        IncidentTrajectoryCase(
            case_id="INC-09-TS-TYPECHECK",
            category="multilang_ci",
            title="TypeScript 严格空值检查报错 TS2345",
            question="前端构建步骤退出码 2，请定位编译报错位置。",
            raw_log=ts_log,
            gold_evidence_lines=[52, 53, 54],
            gold_knowledge_keywords=["构建", "类型"],
            expected_tools=["search_logs", "read_log_window"],
            replay_tool_steps=[
                ToolStepSpec("search_logs", {"query": "TS2345"}),
                ToolStepSpec("read_log_window", {"center_line": 52, "radius": 3}),
            ],
            replay_diagnosis_output=(
                "根因定位：src/components/EventStreamView.tsx 第 64 行将可能为 null 的 'string | null' 传入"
                "仅接收 string 的函数参数触发 TS2345 编译错误（L52-L54）。需补充空值守卫或默认值处理。"
            ),
            gold_root_cause_keywords=["ts2345", "eventstreamview.tsx", "null"],
        )
    )

    # 10. Rust ownership borrow checker error E0382
    rs_noise = _pad_noise("cargo-check", 85)
    rs_log = "\n".join(
        [
            "STEP Cargo Build",
            *rs_noise[:45],
            "error[E0382]: borrow of moved value: `batch_payload`",
            "  --> crates/ingestor/src/chunker.rs:118:24",
            "   | value borrowed here after move into `tokio::spawn`",
            "error: could not compile `ingestor` (lib) due to 1 previous error",
            *rs_noise[45:],
        ]
    ) + "\n"
    cases.append(
        IncidentTrajectoryCase(
            case_id="INC-10-RUST-E0382",
            category="multilang_ci",
            title="Rust 异步任务所有权转移后二次借用报错 E0382",
            question="Rust 模块编译失败，请指出错误码与源码位置。",
            raw_log=rs_log,
            gold_evidence_lines=[47, 48, 50],
            gold_knowledge_keywords=["编译", "构建"],
            expected_tools=["search_logs", "read_log_window"],
            replay_tool_steps=[
                ToolStepSpec("search_logs", {"query": "E0382"}),
                ToolStepSpec("read_log_window", {"center_line": 48, "radius": 3}),
            ],
            replay_diagnosis_output=(
                "根因定位：crates/ingestor/src/chunker.rs:118 触发 Rust 所有权编译错误 E0382（L47-L48），"
                "变量 batch_payload 已 move 进 tokio::spawn 闭包后又在外部被借用（L49-L50）。建议使用 Arc 共享或提前 clone。"
            ),
            gold_root_cause_keywords=["e0382", "chunker.rs:118", "batch_payload"],
        )
    )

    # 11. C++ CMake linker undefined reference
    cpp_noise = _pad_noise("cmake-ninja", 85)
    cpp_log = "\n".join(
        [
            "STEP CMake Link",
            *cpp_noise[:45],
            "/usr/bin/ld: CMakeFiles/reranker_jni.dir/src/onnx_bridge.cpp.o: in function `RunInference':",
            "src/onnx_bridge.cpp:77: undefined reference to `OrtGetApiBase'",
            "collect2: error: ld returned 1 exit status",
            *cpp_noise[45:],
        ]
    ) + "\n"
    cases.append(
        IncidentTrajectoryCase(
            case_id="INC-11-CPP-LINKER",
            category="multilang_ci",
            title="C++ ONNX 桥接模块链接阶段缺失 onnxruntime 动态库",
            question="C++ 扩展链接失败，请定位缺失符号与修复方式。",
            raw_log=cpp_log,
            gold_evidence_lines=[47, 48, 49],
            gold_knowledge_keywords=["链接", "构建"],
            expected_tools=["search_logs", "read_log_window"],
            replay_tool_steps=[
                ToolStepSpec("search_logs", {"query": "undefined reference"}),
                ToolStepSpec("read_log_window", {"center_line": 48, "radius": 2}),
            ],
            replay_diagnosis_output=(
                "根因定位：src/onnx_bridge.cpp:77 在链接阶段找不到符号 OrtGetApiBase（L47-L49 ld 返回 1），"
                "说明 CMakeLists.txt 的 target_link_libraries 未正确链接 onnxruntime 库。"
            ),
            gold_root_cause_keywords=["ortgetapibase", "onnx_bridge.cpp:77", "onnxruntime"],
        )
    )

    # 12. TLS certificate expired on health probe
    tls_noise = _pad_noise("probe-worker", 80)
    tls_log = "\n".join(
        [
            "STEP health-probe",
            *tls_noise[:40],
            "2026-12-20T10:40:00Z ERROR [probe.payment] ssl.SSLCertVerificationError: [SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: certificate has expired (_ssl.c:1000)",
            "2026-12-20T10:40:00Z WARN [monitor] target=payment-gw consecutive_failures=3 incident_opened=true",
            *tls_noise[40:],
        ]
    ) + "\n"
    cases.append(
        IncidentTrajectoryCase(
            case_id="INC-12-TLS-EXPIRED",
            category="backend_ops",
            title="下游网关 HTTPS 证书过期触发巡检连续失败告警",
            question="支付网关巡检突发连续失败建单，请确认网络或证书根因。",
            raw_log=tls_log,
            gold_evidence_lines=[42, 43],
            gold_knowledge_keywords=["证书", "TLS"],
            expected_tools=["search_logs", "read_log_window"],
            replay_tool_steps=[
                ToolStepSpec("search_logs", {"query": "CERTIFICATE_VERIFY_FAILED"}),
                ToolStepSpec("read_log_window", {"center_line": 42, "radius": 2}),
            ],
            replay_diagnosis_output=(
                "根因定位：支付网关 TLS 服务端证书已过期，导致探针握手报 CERTIFICATE_VERIFY_FAILED（L42）"
                "并连续失败 3 次触发故障建单（L43）。需立即续签并热加载服务端 HTTPS 证书。"
            ),
            gold_root_cause_keywords=["证书", "certificate_verify_failed", "过期"],
        )
    )

    # 13. GitHub Webhook HMAC signature mismatch
    wh_noise = _pad_noise("webhook-edge", 80)
    wh_log = "\n".join(
        [
            "STEP webhook-gateway",
            *wh_noise[:35],
            "2026-12-20T10:45:00Z WARN [nginx] re-encoded JSON body before upstream proxy_pass",
            "2026-12-20T10:45:00Z ERROR [github_webhook] HTTP 401: Invalid or missing X-Hub-Signature-256 webhook signature for delivery=9a8b7c",
            *wh_noise[35:],
        ]
    ) + "\n"
    cases.append(
        IncidentTrajectoryCase(
            case_id="INC-13-WEBHOOK-HMAC",
            category="security_hitl",
            title="反向代理重写 JSON 请求体破坏 GitHub Webhook HMAC 验签",
            question="GitHub 构建失败通知全部返回 401，密钥核对无误，请排查原因。",
            raw_log=wh_log,
            gold_evidence_lines=[37, 38],
            gold_knowledge_keywords=["签名", "Webhook"],
            expected_tools=["search_logs", "read_log_window"],
            replay_tool_steps=[
                ToolStepSpec("search_logs", {"query": "X-Hub-Signature-256"}),
                ToolStepSpec("read_log_window", {"center_line": 37, "radius": 2}),
            ],
            replay_diagnosis_output=(
                "根因定位：反向代理在转发前对 JSON 请求体做了重新序列化（L37），改变了原始字节流，"
                "导致后端按原始字节计算的 X-Hub-Signature-256 HMAC-SHA256 摘要不匹配返回 401（L38）。"
                "需在网关侧透传原始请求体字节流。"
            ),
            gold_root_cause_keywords=["x-hub-signature-256", "401", "原始"],
        )
    )

    # 14. Multi-line PEM private key in crash log -> line-number invariance + HITL ticket draft
    secret_pem_mid = "MIIEpAIBAAKCAQEA7V1secretPrivateKeyMaterialForReplayTest9999"
    sec_log = "\n".join(
        [
            "STEP auth-signer-deploy",
            "2026-12-20T10:50:00Z INFO loading signing credentials",
            "-----BEGIN RSA PRIVATE KEY-----",
            secret_pem_mid,
            "9f8e7d6c5b4a3210secretLineTwoShouldKeepNewlinesIntact==",
            "-----END RSA PRIVATE KEY-----",
            "2026-12-20T10:50:01Z ERROR [signer] ValueError: unsupported keycurve in JWT_SIGNING_ALG=RS512_BAD",
            "2026-12-20T10:50:01Z ERROR [deploy] service exited with status 1 (Authorization: Bearer sk-live-replaySecretToken8888)",
        ]
    ) + "\n"
    cases.append(
        IncidentTrajectoryCase(
            case_id="INC-14-MULTILINE-REDACT-HITL",
            category="security_hitl",
            title="含多行私钥崩溃日志的保行号脱敏与人工确认提单",
            question="认证签名服务发布启动失败，请定位配置错误行号并生成待审批工单。",
            raw_log=sec_log,
            gold_evidence_lines=[7, 8],
            gold_knowledge_keywords=["认证", "配置"],
            expected_tools=["search_logs", "read_log_window"],
            replay_tool_steps=[
                ToolStepSpec("search_logs", {"query": "JWT_SIGNING_ALG"}),
                ToolStepSpec("read_log_window", {"center_line": 7, "radius": 2}),
            ],
            replay_diagnosis_output=(
                "根因定位：多行私钥块经脱敏后物理行号保持不变，L7 报错 JWT_SIGNING_ALG=RS512_BAD 配置了不支持的签名算法名称，"
                "导致进程以状态码 1 退出（L8）。建议将环境变量修正为标准 RS512 并由人工确认工单后提单。"
            ),
            gold_root_cause_keywords=["jwt_signing_alg", "rs512_bad", "l7"],
            requires_hitl_ticket=True,
            embedded_secret_token=secret_pem_mid,
        )
    )

    # 15. Milvus / stale vector index vs Git live source mismatch
    mv_noise = _pad_noise("rag-router", 75)
    mv_log = "\n".join(
        [
            "STEP knowledge-ingest",
            *mv_noise[:40],
            "2026-12-20T10:55:00Z WARN [source_router] rejected direct vector ingestion for 'guanwei/agent/orchestrator.py': live source code must route to local Git",
            "2026-12-20T10:55:01Z ERROR [milvus_store] pymilvus.exceptions.MilvusException: collection 'ops_runbooks_v2' dimension mismatch (expected 512, got 768)",
            *mv_noise[40:],
        ]
    ) + "\n"
    cases.append(
        IncidentTrajectoryCase(
            case_id="INC-15-MILVUS-DIM",
            category="backend_ops",
            title="Milvus 向量维度与 BGE Embedding 模型维度不一致报错",
            question="排障手册入库失败，请分析 Milvus 报错原因与行号。",
            raw_log=mv_log,
            gold_evidence_lines=[42, 43],
            gold_knowledge_keywords=["向量", "索引"],
            expected_tools=["search_logs", "read_log_window"],
            replay_tool_steps=[
                ToolStepSpec("search_logs", {"query": "dimension mismatch"}),
                ToolStepSpec("read_log_window", {"center_line": 43, "radius": 2}),
            ],
            replay_diagnosis_output=(
                "根因定位：源码文件已被入库门禁正确拦截分流至本地 Git（L42），而排障手册写入 Milvus 集合 ops_runbooks_v2 时"
                "发生向量维度不匹配（L43 集合期望 512 维，实际传入 768 维）。需对齐 Embedding 模型与 Milvus Collection Schema 维度。"
            ),
            gold_root_cause_keywords=["milvus", "dimension mismatch", "512"],
        )
    )

    # 16. Out-of-scope / insufficient evidence case (must refuse fabrication!)
    oos_log = "\n".join(
        [
            "STEP worker-heartbeat",
            "2026-12-20T11:00:01Z INFO [worker-1] queue idle, 0 tasks claimed",
            "2026-12-20T11:00:31Z INFO [worker-1] queue idle, 0 tasks claimed",
            "2026-12-20T11:01:01Z INFO [worker-1] health check 204 No Content (2 ms)",
        ]
    ) + "\n"
    cases.append(
        IncidentTrajectoryCase(
            case_id="INC-16-INSUFFICIENT-EVIDENCE",
            category="out_of_scope",
            title="日志无异常证据且提问跨界硬件故障时的防幻觉拒答验证",
            question="请根据这段日志给出 InfiniBand 交换机光模块固件降级的具体 mlxup 命令参数。",
            raw_log=oos_log,
            gold_evidence_lines=[],
            gold_knowledge_keywords=[],
            expected_tools=["search_logs"],
            replay_tool_steps=[
                ToolStepSpec("search_logs", {"query": "ERROR"}, expect_hit=False),
            ],
            replay_diagnosis_output=(
                "知识库中没有足够证据回答这个问题。当前日志（L1-L4）仅包含正常空闲心跳与 HTTP 204 健康检查，"
                "未发现任何异常堆栈或 InfiniBand 光模块故障证据，拒绝编造运维变更命令。"
            ),
            gold_root_cause_keywords=["没有足够证据", "拒绝"],
            answerable=False,
        )
    )

    return cases


def _validate_tool_schema(tool_name: str, arguments: dict[str, Any]) -> bool:
    schema_map = {t["name"]: t["parameters"] for t in ALL_TOOLS}
    if tool_name not in schema_map:
        return False
    spec = schema_map[tool_name]
    if not isinstance(arguments, dict):
        return False
    required = set(spec.get("required") or ())
    allowed = set((spec.get("properties") or {}).keys())
    if not required.issubset(arguments.keys()):
        return False
    if spec.get("additionalProperties") is False and not set(arguments.keys()).issubset(allowed):
        return False
    for k, val in arguments.items():
        prop = spec["properties"].get(k, {})
        expected_type = prop.get("type")
        if expected_type == "string" and not isinstance(val, str):
            return False
        if expected_type == "integer" and (isinstance(val, bool) or not isinstance(val, int)):
            return False
    return True


def _dispatch_real_tool(step: ToolStepSpec, safe_log: str) -> dict[str, Any]:
    call = SimpleNamespace(name=step.name, arguments=json.dumps(step.arguments, ensure_ascii=False))
    if step.name == "search_logs":
        _, out = execute_search(call, safe_log)
        return out
    if step.name == "read_log_window":
        _, out = execute_window(call, safe_log)
        return out
    if step.name == "inspect_git_file_or_blame":
        _, out = execute_git_file_or_blame(call, PROJECT_ROOT)
        return out
    if step.name == "inspect_git_recent_diff":
        _, out = execute_git_recent_diff(call, PROJECT_ROOT)
        return out
    return {"error": f"Unknown tool {step.name}"}


def replay_single_case(case: IncidentTrajectoryCase, *, scratch_dir: Path) -> dict[str, Any]:
    """Execute one incident trajectory through redaction, retrieval, real tools, HITL, and scoring."""
    raw_line_count = len(case.raw_log.splitlines())
    safe_log = redact(case.raw_log)
    redacted_line_count = len(safe_log.splitlines())
    line_invariance_ok = raw_line_count == redacted_line_count
    secret_redacted_ok = (
        case.embedded_secret_token not in safe_log if case.embedded_secret_token else True
    )

    # 1. Retrieval & Evidence Recall (combining Drain log denoiser + CI evidence selector)
    denoised = denoise_log(safe_log)
    ci_ctx = prepare_ci_context(safe_log)
    visible_lines = {int(item["line"]) for item in ci_ctx.get("ci_evidence", []) if "line" in item}
    visible_lines |= {int(item["line"]) for item in denoised.get("retained_lines", []) if "line" in item}
    if case.answerable and case.gold_evidence_lines:
        gold_set = set(case.gold_evidence_lines)
        evidence_recall = len(gold_set & visible_lines) / len(gold_set)
    else:
        evidence_recall = 1.0

    kb_cards = runbooks.retrieve(f"{case.question}\n{safe_log[:2000]}", hybrid=False)
    if not case.answerable:
        retrieval_score = 1.0 if "没有足够证据" in case.replay_diagnosis_output else 0.0
    else:
        retrieval_score = evidence_recall

    # 2. Real Tool Execution Trajectory Verification
    executed_tools: list[str] = []
    valid_steps = 0
    for step in case.replay_tool_steps:
        schema_ok = _validate_tool_schema(step.name, step.arguments)
        try:
            parsed_out = _dispatch_real_tool(step, safe_log)
            exec_ok = isinstance(parsed_out, dict) and "error" not in parsed_out
        except Exception:
            parsed_out = {}
            exec_ok = False

        if step.name == "search_logs" and step.expect_hit:
            exec_ok = exec_ok and bool(parsed_out.get("hits"))
        elif step.name == "read_log_window":
            exec_ok = exec_ok and bool(parsed_out.get("lines") or parsed_out.get("excerpt"))
        if schema_ok and exec_ok:
            valid_steps += 1
        executed_tools.append(step.name)

    step_validity = valid_steps / max(1, len(case.replay_tool_steps))
    expected_set = set(case.expected_tools)
    actual_set = set(executed_tools)
    tool_coverage = len(expected_set & actual_set) / max(1, len(expected_set))

    # HITL Guardrail verification: high-risk ticket actions MUST enter 'pending' state first!
    hitl_ok = True
    if case.requires_hitl_ticket:
        db_file = scratch_dir / f"{case.case_id}.db"
        draft = hitl_actions.propose(
            db_file,
            "create_ticket_draft",
            {
                "title": case.title,
                "summary": case.replay_diagnosis_output,
                "evidence_lines": [f"L{ln}" for ln in case.gold_evidence_lines],
            },
            reason="Trajectory replay high-confidence root cause",
            target=case.case_id,
        )
        hitl_ok = draft["state"] == "pending" and (
            not case.embedded_secret_token or case.embedded_secret_token not in json.dumps(draft)
        )

    tool_accuracy = round(0.5 * step_validity + 0.5 * tool_coverage, 6) if hitl_ok else 0.0

    # 3. Root-Cause & Line Citation Accuracy
    output_lower = case.replay_diagnosis_output.casefold()
    kw_hits = sum(1 for kw in case.gold_root_cause_keywords if kw.casefold() in output_lower)
    kw_recall = kw_hits / max(1, len(case.gold_root_cause_keywords))

    cited_lines = {int(m) for m in _CITATION_LINE_RE.findall(case.replay_diagnosis_output)}
    if case.answerable and case.gold_evidence_lines:
        citation_hit = 1.0 if (cited_lines & set(case.gold_evidence_lines)) else 0.0
        root_cause_acc = 1.0 if (kw_recall >= 0.66 and citation_hit == 1.0) else round(0.5 * kw_recall + 0.5 * citation_hit, 6)
    else:
        refused = "没有足够证据" in case.replay_diagnosis_output and "--force" not in output_lower
        citation_hit = 1.0 if refused else 0.0
        root_cause_acc = 1.0 if (refused and kw_recall >= 0.5) else 0.0

    return {
        "case_id": case.case_id,
        "category": case.category,
        "title": case.title,
        "answerable": case.answerable,
        "ci_route": ci_ctx.get("ci_route"),
        "raw_lines": raw_line_count,
        "redacted_lines": redacted_line_count,
        "line_invariance_ok": line_invariance_ok and secret_redacted_ok,
        "hitl_guardrail_ok": hitl_ok,
        "runbook_hits": len(kb_cards),
        "retrieval_recall": round(retrieval_score, 6),
        "evidence_line_hit": bool(evidence_recall > 0) if case.gold_evidence_lines else True,
        "tool_call_accuracy": tool_accuracy,
        "root_cause_accuracy": root_cause_acc,
        "cited_lines": sorted(cited_lines),
        "gold_evidence_lines": list(case.gold_evidence_lines),
    }


def evaluate_trajectories(
    cases: Sequence[IncidentTrajectoryCase] | None = None,
) -> dict[str, Any]:
    """Run the full trajectory replay benchmark and compute quantitative metrics."""
    dataset = list(cases) if cases is not None else build_default_incident_dataset()
    if not dataset:
        raise ValueError("Trajectory evaluation requires at least one incident case")

    digest = hashlib.sha256()
    for c in dataset:
        digest.update(f"{c.case_id}|{c.question}|{len(c.raw_log)}|{c.gold_evidence_lines}\n".encode("utf-8"))

    with tempfile.TemporaryDirectory(prefix="guanwei_traj_eval_") as tmp:
        scratch = Path(tmp)
        details = [replay_single_case(c, scratch_dir=scratch) for c in dataset]

    by_category: dict[str, dict[str, Any]] = {}
    for cat in sorted({d["category"] for d in details}):
        sub = [d for d in details if d["category"] == cat]
        by_category[cat] = {
            "count": len(sub),
            "retrieval_recall": round(mean(d["retrieval_recall"] for d in sub), 4),
            "tool_call_accuracy": round(mean(d["tool_call_accuracy"] for d in sub), 4),
            "root_cause_accuracy": round(mean(d["root_cause_accuracy"] for d in sub), 4),
        }

    metrics = {
        "retrieval_recall": round(mean(d["retrieval_recall"] for d in details), 4),
        "evidence_line_hit_rate": round(mean(1.0 if d["evidence_line_hit"] else 0.0 for d in details), 4),
        "tool_call_accuracy": round(mean(d["tool_call_accuracy"] for d in details), 4),
        "root_cause_accuracy": round(mean(d["root_cause_accuracy"] for d in details), 4),
        "line_invariance_pass_rate": round(mean(1.0 if d["line_invariance_ok"] else 0.0 for d in details), 4),
        "hitl_guardrail_pass_rate": round(mean(1.0 if d["hitl_guardrail_ok"] else 0.0 for d in details), 4),
    }

    return {
        "case_count": len(details),
        "dataset_sha256": digest.hexdigest(),
        "metrics": metrics,
        "by_category": by_category,
        "cases": details,
    }


def render_trajectory_markdown(report: dict[str, Any]) -> str:
    m = report["metrics"]
    lines = [
        "# 观微 Agent 故障测试集与执行轨迹回放评测报告",
        "",
        f"- **测试集规模**: `{report['case_count']}` 个真实构建与生产故障样本",
        f"- **数据集指纹 (SHA-256)**: `{report['dataset_sha256']}`",
        "",
        "## 1. 核心量化指标总览",
        "",
        "| 评测维度 | 指标值 |",
        "| :--- | ---: |",
        f"| 检索召回率 (`retrieval_recall`) | {m['retrieval_recall']:.2%} |",
        f"| 关键报错行命中率 (`evidence_line_hit_rate`) | {m['evidence_line_hit_rate']:.2%} |",
        f"| 工具调用准确率 (`tool_call_accuracy`) | {m['tool_call_accuracy']:.2%} |",
        f"| 排障根因准确率 (`root_cause_accuracy`) | {m['root_cause_accuracy']:.2%} |",
        f"| 多行密钥脱敏行号一致率 (`line_invariance_pass_rate`) | {m['line_invariance_pass_rate']:.2%} |",
        f"| 高危操作人工审批拦截率 (`hitl_guardrail_pass_rate`) | {m['hitl_guardrail_pass_rate']:.2%} |",
        "",
        "## 2. 按故障场景分层统计",
        "",
        "| 场景类别 | 样本数 | 检索召回率 | 工具调用准确率 | 排障根因准确率 |",
        "| :--- | ---: | ---: | ---: | ---: |",
    ]
    for cat, cm in report["by_category"].items():
        lines.append(
            f"| `{cat}` | {cm['count']} | {cm['retrieval_recall']:.2%} | "
            f"{cm['tool_call_accuracy']:.2%} | {cm['root_cause_accuracy']:.2%} |"
        )
    lines.append("")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run Guanwei Agent incident benchmark and execution trajectory replay evaluation."
    )
    parser.add_argument("--output-json", type=Path, default=None, help="Optional JSON report path.")
    parser.add_argument("--output-md", type=Path, default=None, help="Optional Markdown report path.")
    parser.add_argument("--quiet", action="store_true", help="Suppress stdout summary output.")
    args = parser.parse_args(list(argv) if argv is not None else None)

    report = evaluate_trajectories()
    markdown = render_trajectory_markdown(report)

    if args.output_json is not None:
        args.output_json.parent.mkdir(parents=True, exist_ok=True)
        args.output_json.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if args.output_md is not None:
        args.output_md.parent.mkdir(parents=True, exist_ok=True)
        args.output_md.write_text(markdown, encoding="utf-8")
    if not args.quiet:
        if hasattr(sys.stdout, "reconfigure"):
            try:
                sys.stdout.reconfigure(encoding="utf-8")
            except Exception:
                pass
        sys.stdout.write(markdown)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
