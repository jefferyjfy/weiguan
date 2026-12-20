"""Unit tests for Drain-style log template deduplication and multi-language stack extraction."""
from __future__ import annotations

import pytest

from guanwei.retrieval.ci_context import prepare_ci_context, prepare_denoised_ci_context
from guanwei.retrieval.log_denoiser import (
    DrainTemplateMiner,
    denoise_log,
    strip_ansi,
)
from guanwei.tools.log_search import read_log_window


def test_ten_thousand_line_noisy_log_filters_99_percent_and_reduces_tokens_over_80_percent():
    lines: list[str] = ["STEP build-and-test"]
    # 4,500 lines of ANSI progress bars, package downloads, and CMake object build lines
    for i in range(1, 1501):
        lines.append(f"\x1b[32m[{(i % 100):3d}%]\x1b[0m Building CXX object CMakeFiles/core.dir/unit_{i}.cpp.o")
        lines.append(f"Downloading https://files.pythonhosted.org/packages/pkg_{i}-1.2.3-py3-none-any.whl (12.4 MB)")
        lines.append(f"  |████████████████████------| {(i % 99) + 1}% {i}/1500 [00:12<00:03, 124.5MB/s] ETA 00:03")
    # 5,450 lines of high-frequency Drain variable service logs + healthchecks
    for i in range(1, 5451):
        if i % 5 == 0:
            lines.append(f'10.24.8.{i % 250} - - "GET /healthz HTTP/1.1" 200 2')
        else:
            lines.append(
                f"2026-12-20T09:15:{i % 60:02d}.123Z INFO [worker-{i % 8}] "
                f"Processed batch_id={100000 + i} req=550e8400-e29b-41d4-a716-446655440000 latency={11 + (i % 9)}ms"
            )

    # Actual failure block near the bottom (physical line numbers around L9952+)
    lines.extend([
        "STEP pytest-integration",
        "2026-12-20T09:16:02.500Z WARN [checkout] Retrying settlement batch_id=9001",
        "Traceback (most recent call last):",
        '  File "/usr/local/lib/python3.12/site-packages/fastapi/routing.py", line 299, in app',
        "    raw_response = await run_endpoint_function(dependant=dependant, values=values)",
        '  File "guanwei/services/settlement.py", line 142, in settle_invoice',
        "    unit_ratio = total_cents / active_shares",
        "ZeroDivisionError: division by zero",
        "##[error]Process completed with exit code 1.",
    ])

    raw_log = "\n".join(lines)
    total_raw_lines = len(raw_log.splitlines())
    assert total_raw_lines >= 9950

    report = denoise_log(raw_log)
    stats = report["stats"]

    # Quantitative assertions aligned with production targets (~99% lines filtered, >=80% tokens saved)
    assert stats["raw_line_count"] == total_raw_lines
    assert stats["filtered_line_ratio"] >= 0.985
    assert stats["token_reduction_ratio"] >= 0.80
    assert stats["folded_duplicate_lines"] >= 4000

    # Zero physical line-number drift verification against raw splitlines & read_log_window
    raw_split = raw_log.splitlines()
    assert report["retained_lines"]
    for item in report["retained_lines"]:
        ln = item["line"]
        assert item["text"] == strip_ansi(raw_split[ln - 1])[:500]
        win = read_log_window(raw_log, center_line=ln, radius=0)
        assert win["lines"][0]["line"] == ln

    # User repository file ranks ahead of third-party site-packages
    candidates = report["candidate_files"]
    assert candidates[0]["path"] == "guanwei/services/settlement.py"
    assert candidates[0]["source_line"] == 142
    assert candidates[0]["third_party"] is False
    assert "ZeroDivisionError" in report["error_keywords"]


def test_java_nested_caused_by_chain_expands_to_innermost_root_cause():
    lines = [
        "2026-12-20 10:00:01 INFO Starting order dispatch",
        "2026-12-20 10:00:02 WARN Tx retry count=1",
        'Exception in thread "http-nio-8080-exec-4" org.springframework.dao.CannotAcquireLockException: could not execute statement',
        "\tat org.springframework.orm.jpa.vendor.HibernateJpaDialect.convertHibernateAccessException(HibernateJpaDialect.java:269)",
        "\tat com.guanwei.order.OrderService.placeOrder(OrderService.java:118)",
        "Caused by: org.hibernate.exception.LockAcquisitionException: could not execute statement",
        "\tat org.hibernate.exception.internal.SQLStateConversionDelegate.convert(SQLStateConversionDelegate.java:130)",
        "\t... 24 more",
        "Caused by: org.postgresql.util.PSQLException: ERROR: deadlock detected",
        "\tat org.postgresql.core.v3.QueryExecutorImpl.receiveErrorResponse(QueryExecutorImpl.java:2725)",
        "\tat com.guanwei.order.OrderRepository.lockInventoryRow(OrderRepository.java:74)",
        "\t... 29 more",
    ]
    report = denoise_log("\n".join(lines))
    assert report["exception_blocks"]
    block = report["exception_blocks"][0]
    assert block["language"] == "java"
    retained_numbers = {row["line"] for row in report["retained_lines"]}
    # Pre-context line 1-2, outer exception line 3, and innermost Caused by lines 9 & 11 must all be retained
    assert {3, 5, 6, 9, 11}.issubset(retained_numbers)

    user_paths = [c for c in report["candidate_files"] if "com/guanwei" in c["path"] or "Order" in c["path"]]
    assert any(c["path"] == "OrderRepository.java" and c["source_line"] == 74 for c in user_paths)
    assert "deadlock detected" in [k.casefold() for k in report["error_keywords"]]


def test_go_panic_rust_borrow_cpp_cmake_and_typescript_stacks():
    # 1. Go panic + goroutine stack
    go_log = "\n".join([
        "=== RUN   TestDispatch",
        "panic: runtime error: invalid memory address or nil pointer dereference",
        "[signal SIGSEGV: segmentation violation code=0x1 addr=0x0 pc=0x61d4a2]",
        "",
        "goroutine 19 [running]:",
        "github.com/jefferyjfy/weiguan/internal/gateway.Dispatch(0xc00012a000, 0x0)",
        "\tinternal/gateway/router.go:88 +0x1a2",
        "github.com/jefferyjfy/weiguan/internal/gateway.TestDispatch(0xc0001024e0)",
        "\tinternal/gateway/router_test.go:31 +0x65",
    ])
    go_res = denoise_log(go_log)
    assert any(c["path"] == "internal/gateway/router.go" and c["source_line"] == 88 for c in go_res["candidate_files"])
    assert "panic" in [k.casefold() for k in go_res["error_keywords"]]

    # 2. Rust compiler error + C++/CMake build errors
    native_log = "\n".join([
        "   Compiling indexer v0.2.0 (/workspace/indexer)",
        "error[E0382]: borrow of moved value: `batch`",
        "  --> src/ingestor.rs:54:20",
        "   |",
        "52 |     consume(batch);",
        "   |             ----- value moved here",
        "54 |     println!(\"{:?}\", batch.len());",
        "   |                      ^^^^^ value borrowed here after move",
        "src/native/simd_distance.cpp:129:14: fatal error: immintrin_ext.h: No such file or directory",
        "  129 | #include <immintrin_ext.h>",
        "      |          ^~~~~~~~~~~~~~~~~",
        "CMake Error at CMakeLists.txt:41 (find_package):",
        "  Could not find a package configuration file provided by \"MilvusSDK\".",
    ])
    native_res = denoise_log(native_log)
    paths = {(c["path"], c["source_line"]) for c in native_res["candidate_files"]}
    assert ("src/ingestor.rs", 54) in paths
    assert ("src/native/simd_distance.cpp", 129) in paths
    assert ("CMakeLists.txt", 41) in paths
    assert "E0382" in native_res["error_keywords"]

    # 3. Node.js / TypeScript
    ts_log = "\n".join([
        "src/ui/stream_client.ts(63,11): error TS2322: Type 'null' is not assignable to type 'string'.",
        "TypeError: Cannot read properties of undefined (reading 'task_id')",
        "    at SSEController.reconnect (/app/src/ui/sse_controller.ts:107:29)",
        "    at Layer.handle [as handle_request] (/app/node_modules/express/lib/router/layer.js:95:5)",
    ])
    ts_res = denoise_log(ts_log)
    assert ts_res["candidate_files"][0]["path"] in (
        "/app/src/ui/sse_controller.ts",
        "src/ui/stream_client.ts",
    )
    assert ts_res["candidate_files"][0]["third_party"] is False
    assert "TS2322" in ts_res["error_keywords"]
    assert "TypeError" in ts_res["error_keywords"]


def test_drain_template_miner_clusters_volatile_variables_and_ci_context_integration():
    miner = DrainTemplateMiner()
    for i in range(50):
        cluster = miner.add_line(
            i + 1,
            f"2026-12-20T12:00:{i:02d}Z INFO shard={i} ip=192.168.1.{i} took={i * 3}ms",
        )
    assert len(miner.clusters) == 1
    assert cluster.count == 50

    short_log = "STEP lint\nsrc/app.py:19: F401 unused import"
    legacy_ctx = prepare_ci_context(short_log)
    assert set(legacy_ctx) == {"ci", "ci_route", "ci_evidence"}
    enriched_ctx = prepare_denoised_ci_context(short_log)
    assert enriched_ctx["denoise_stats"]["raw_line_count"] == 2
    assert enriched_ctx["candidate_files"][0]["path"] == "src/app.py"
