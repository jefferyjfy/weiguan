"""Unit and concurrency tests for Redis Lua rate limiting, debounce, idempotency, and error cache."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import MagicMock

import pytest
import redis

from guanwei.security.redis_guard import (
    IDEMPOTENCY_CLAIM_LUA,
    IDEMPOTENCY_COMPLETE_LUA,
    IDEMPOTENCY_RELEASE_LUA,
    SLIDING_WINDOW_LUA,
    InMemoryRedisClient,
    RedisGuard,
    normalize_error_signature,
)


def test_real_redis_client_lua_dispatch_and_strict_vs_fallback(monkeypatch):
    """Verify RedisGuard.from_url connects via real redis.Redis.from_url and invokes atomic Lua EVAL."""
    mock_redis = MagicMock(spec=redis.Redis)
    mock_redis.ping.return_value = True
    mock_redis.eval.side_effect = [
        [1, 1, 0],
        [b"NEW", b""],
        1,
    ]
    mock_redis.set.return_value = True
    mock_redis.get.return_value = '{"runbook":"DB-01","token":"***"}'

    monkeypatch.setattr(redis.Redis, "from_url", lambda url, **kw: mock_redis)

    guard = RedisGuard.from_url("redis://localhost:6379/0", strict=True)
    assert guard.is_external_redis is True

    win = guard.allow_sliding_window("user:alice", limit=10, window_ms=60_000, now_ms=1000)
    assert win.allowed is True and win.current_count == 1
    assert mock_redis.eval.call_args_list[0].args[0] == SLIDING_WINDOW_LUA

    claim = guard.claim_idempotency("api", "key-1", "abcdef1234")
    assert claim.status == "NEW"
    assert mock_redis.eval.call_args_list[1].args[0] == IDEMPOTENCY_CLAIM_LUA

    assert guard.complete_idempotency("api", "key-1", "abcdef1234", "task-99") is True
    assert mock_redis.eval.call_args_list[2].args[0] == IDEMPOTENCY_COMPLETE_LUA

    assert guard.debounce_alert("orders", "psycopg pool exhausted", ttl_seconds=30) is True
    mock_redis.set.assert_called_once()
    assert mock_redis.set.call_args.kwargs["nx"] is True
    assert mock_redis.set.call_args.kwargs["ex"] == 30

    assert guard.get_cached_error_diagnosis("psycopg pool exhausted") == {
        "runbook": "DB-01",
        "token": "***",
    }

    # Unreachable Redis raises in strict=True mode, falls back cleanly in strict=False mode.
    failing_redis = MagicMock(spec=redis.Redis)
    failing_redis.ping.side_effect = redis.ConnectionError("refused")
    monkeypatch.setattr(redis.Redis, "from_url", lambda url, **kw: failing_redis)

    with pytest.raises(redis.ConnectionError):
        RedisGuard.from_url("redis://127.0.0.1:6399/0", strict=True)

    fallback = RedisGuard.from_url("redis://127.0.0.1:6399/0", strict=False)
    assert fallback.is_external_redis is False
    assert fallback.allow_sliding_window("user:bob", limit=2, now_ms=500).allowed is True


def test_sliding_window_lua_boundary_and_multithreaded_concurrency():
    """Verify millisecond sliding-window boundary expiry and atomic concurrency under burst load."""
    guard = RedisGuard(InMemoryRedisClient())

    # Burst of 24 concurrent threads against limit=5 at t=10_000ms.
    barrier = Barrier(12, timeout=10)

    def _hit(_: int) -> bool:
        barrier.wait()
        return guard.allow_sliding_window("api:burst", limit=5, window_ms=60_000, now_ms=10_000).allowed

    with ThreadPoolExecutor(max_workers=12) as pool:
        admitted = sum(pool.map(_hit, range(24)))
    assert admitted == 5

    denied = guard.allow_sliding_window("api:burst", limit=5, window_ms=60_000, now_ms=25_000)
    assert denied.allowed is False
    assert denied.current_count == 5
    assert denied.retry_after_ms == 45_000

    # At exact t = 10_000 + 60_000 = 70_000ms, old entries expire inclusively.
    recovered = guard.allow_sliding_window("api:burst", limit=5, window_ms=60_000, now_ms=70_000)
    assert recovered.allowed is True
    assert recovered.current_count == 1


def test_alert_debounce_normalizes_timestamps_uuids_and_respects_ttl():
    """High-frequency duplicate alerts with different timestamps/UUIDs/PIDs are suppressed within TTL."""
    guard = RedisGuard(InMemoryRedisClient())
    err_1 = "2026-12-20T10:00:01Z ERROR [pid=1021] req=550e8400-e29b-41d4-a716-446655440000 pool timeout after 3001ms"
    err_2 = "2026-12-20T10:00:04Z ERROR [pid=9982] req=11111111-2222-3333-4444-555555555555 pool timeout after 3019ms"
    assert normalize_error_signature(err_1) == normalize_error_signature(err_2)

    assert guard.debounce_alert("orders-service", err_1, ttl_seconds=60, now_ms=100_000) is True
    # Duplicate storm within 60s window is suppressed.
    assert guard.debounce_alert("orders-service", err_2, ttl_seconds=60, now_ms=120_000) is False
    # Different service target is NOT suppressed.
    assert guard.debounce_alert("billing-service", err_2, ttl_seconds=60, now_ms=120_000) is True
    # After 60s TTL expires (t=160_000ms), alert is admitted again.
    assert guard.debounce_alert("orders-service", err_2, ttl_seconds=60, now_ms=160_000) is True


def test_idempotency_claim_replay_conflict_and_rollback_release():
    """Verify atomic Idempotency-Key state transitions: NEW -> REPLAY / CONFLICT / RELEASE."""
    guard = RedisGuard(InMemoryRedisClient())

    first = guard.claim_idempotency("tasks:alice", "idem-01", "hash_aaa", ttl_seconds=120, now_ms=1000)
    assert first.status == "NEW"

    inflight = guard.claim_idempotency("tasks:alice", "idem-01", "hash_aaa", ttl_seconds=120, now_ms=1100)
    assert inflight.status == "REPLAY" and inflight.in_flight is True and inflight.task_id is None

    conflict = guard.claim_idempotency("tasks:alice", "idem-01", "hash_bbb", ttl_seconds=120, now_ms=1200)
    assert conflict.status == "CONFLICT"

    # Simulate DB rollback releasing the pending lock so client can retry cleanly.
    assert guard.release_idempotency("tasks:alice", "idem-01", "hash_aaa", now_ms=1300) is True
    retried = guard.claim_idempotency("tasks:alice", "idem-01", "hash_aaa", ttl_seconds=120, now_ms=1400)
    assert retried.status == "NEW"

    assert guard.complete_idempotency("tasks:alice", "idem-01", "hash_aaa", "task_xyz", ttl_seconds=120, now_ms=1500)
    done_replay = guard.claim_idempotency("tasks:alice", "idem-01", "hash_aaa", ttl_seconds=120, now_ms=1600)
    assert done_replay.status == "REPLAY"
    assert done_replay.in_flight is False
    assert done_replay.task_id == "task_xyz"


def test_error_diagnosis_cache_redacts_secrets_and_expires():
    """Verify recurring error cache scrubs credentials before persistence and honors TTL."""
    guard = RedisGuard(InMemoryRedisClient())
    err = "FATAL: password authentication failed for postgres://admin:SuperSecret99@db:5432/app"
    sig = guard.cache_error_diagnosis(
        err,
        {"root_cause": "Invalid DB credentials", "leaked_header": "Authorization: Bearer sk-secret-999999"},
        ttl_seconds=30,
        now_ms=10_000,
    )
    assert len(sig) == 32

    cached = guard.get_cached_error_diagnosis(
        "FATAL: password authentication failed for postgres://admin:OtherSecret@db:5432/app",
        now_ms=20_000,
    )
    assert cached is not None
    assert cached["root_cause"] == "Invalid DB credentials"
    assert "sk-secret-999999" not in str(cached)

    # Expired after 30s (t=40_000ms).
    assert guard.get_cached_error_diagnosis(sig, is_signature=True, now_ms=40_000) is None
    assert IDEMPOTENCY_RELEASE_LUA.strip().startswith("local key")
