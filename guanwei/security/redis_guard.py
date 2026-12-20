"""Redis-backed atomic rate limiting, alert debounce, idempotency lock, and error cache.

Connects to a real Redis instance via ``REDIS_URL`` and executes atomic Lua scripts
for millisecond sliding-window admission and ``Idempotency-Key`` locking, plus
``SET NX EX`` duplicate-alert debounce and TTL error caching. When no external Redis
server is configured (e.g. local offline unit tests), falls back transparently to a
thread-safe in-memory Redis command/Lua emulator sharing the exact same interface and
boundary semantics.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
import re
import threading
import time
from typing import Any
from uuid import uuid4

import redis

from guanwei.config import (
    DEFAULT_ALERT_DEBOUNCE_SECONDS,
    DEFAULT_ERROR_CACHE_TTL_SECONDS,
    DEFAULT_IDEMPOTENCY_TTL_SECONDS,
    get_redis_url,
)
from guanwei.security.redaction import redact, redact_data


# Atomic millisecond sliding-window rate limiter using a Redis Sorted Set.
# Note: ZREMRANGEBYSCORE upper bound (now_ms - window_ms) is inclusive, matching
# rolling-window expiry at exact t0 + window.
SLIDING_WINDOW_LUA = """
local key = KEYS[1]
local now_ms = tonumber(ARGV[1])
local window_ms = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local member = ARGV[4]

redis.call('ZREMRANGEBYSCORE', key, '-inf', now_ms - window_ms)
local current = redis.call('ZCARD', key)
if current >= limit then
    local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
    local retry_ms = window_ms
    if oldest and #oldest >= 2 then
        retry_ms = math.max(1, (tonumber(oldest[2]) + window_ms) - now_ms)
    end
    return {0, current, retry_ms}
end
redis.call('ZADD', key, now_ms, member)
redis.call('PEXPIRE', key, window_ms)
return {1, current + 1, 0}
"""

# Atomic Idempotency-Key claim: stores "<request_hash>:PENDING" or "<request_hash>:DONE:<task_id>".
IDEMPOTENCY_CLAIM_LUA = """
local key = KEYS[1]
local request_hash = ARGV[1]
local ttl_ms = tonumber(ARGV[2])
local pending_value = ARGV[3]

local existing = redis.call('GET', key)
if not existing then
    redis.call('SET', key, pending_value, 'PX', ttl_ms)
    return {'NEW', ''}
end
local sep = string.find(existing, ':', 1, true)
if not sep then
    return {'CONFLICT', existing}
end
local saved_hash = string.sub(existing, 1, sep - 1)
local saved_state = string.sub(existing, sep + 1)
if saved_hash ~= request_hash then
    return {'CONFLICT', saved_state}
end
return {'REPLAY', saved_state}
"""

# Atomic Idempotency-Key completion: upgrades PENDING -> DONE:<task_id> if hash still matches.
IDEMPOTENCY_COMPLETE_LUA = """
local key = KEYS[1]
local request_hash = ARGV[1]
local final_value = ARGV[2]
local ttl_ms = tonumber(ARGV[3])

local existing = redis.call('GET', key)
if existing then
    local sep = string.find(existing, ':', 1, true)
    if sep and string.sub(existing, 1, sep - 1) ~= request_hash then
        return 0
    end
end
redis.call('SET', key, final_value, 'PX', ttl_ms)
return 1
"""

# Atomic Idempotency-Key rollback on failed downstream transaction.
IDEMPOTENCY_RELEASE_LUA = """
local key = KEYS[1]
local expected = ARGV[1]
if redis.call('GET', key) == expected then
    return redis.call('DEL', key)
end
return 0
"""

_TIMESTAMP_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b"
)
_UUID_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
    re.IGNORECASE,
)
_HEX_RE = re.compile(r"\b0x[0-9a-f]+\b", re.IGNORECASE)
_NUM_RE = re.compile(r"\d+(?:\.\d+)?")
_WS_RE = re.compile(r"\s+")


def normalize_error_signature(text: str) -> str:
    """Build a stable SHA-256 fingerprint for recurring error messages/stacktraces."""
    cleaned = redact(text or "").strip().casefold()
    cleaned = _TIMESTAMP_RE.sub("<ts>", cleaned)
    cleaned = _UUID_RE.sub("<uuid>", cleaned)
    cleaned = _HEX_RE.sub("<hex>", cleaned)
    cleaned = _NUM_RE.sub("<num>", cleaned)
    cleaned = _WS_RE.sub(" ", cleaned).strip()
    return hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:32]


@dataclass(frozen=True)
class SlidingWindowDecision:
    allowed: bool
    current_count: int
    retry_after_ms: int


@dataclass(frozen=True)
class IdempotencyDecision:
    status: str  # "NEW" | "REPLAY" | "CONFLICT"
    task_id: str | None = None
    in_flight: bool = False


class InMemoryRedisClient:
    """Thread-safe in-memory Redis command & Lua script emulator for offline execution."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._strings: dict[str, tuple[str, int | None]] = {}
        self._zsets: dict[str, tuple[dict[str, float], int | None]] = {}

    def _now_ms(self) -> int:
        return int(round(time.time() * 1000))

    def _purge_if_expired(self, key: str, now_ms: int) -> None:
        str_entry = self._strings.get(key)
        if str_entry is not None and str_entry[1] is not None and str_entry[1] <= now_ms:
            self._strings.pop(key, None)
        zset_entry = self._zsets.get(key)
        if zset_entry is not None and zset_entry[1] is not None and zset_entry[1] <= now_ms:
            self._zsets.pop(key, None)

    def ping(self) -> bool:
        return True

    def flushdb(self) -> bool:
        with self._lock:
            self._strings.clear()
            self._zsets.clear()
        return True

    def get(self, key: str, *, _now_ms: int | None = None) -> str | None:
        now_ms = self._now_ms() if _now_ms is None else int(_now_ms)
        with self._lock:
            self._purge_if_expired(key, now_ms)
            entry = self._strings.get(key)
            return entry[0] if entry is not None else None

    def set(
        self,
        key: str,
        value: str,
        *,
        nx: bool = False,
        ex: int | None = None,
        px: int | None = None,
        _now_ms: int | None = None,
    ) -> bool:
        now_ms = self._now_ms() if _now_ms is None else int(_now_ms)
        ttl_ms: int | None = None
        if px is not None:
            ttl_ms = max(1, int(px))
        elif ex is not None:
            ttl_ms = max(1, int(ex)) * 1000
        expires_at = (now_ms + ttl_ms) if ttl_ms is not None else None

        with self._lock:
            self._purge_if_expired(key, now_ms)
            if nx and key in self._strings:
                return False
            self._strings[key] = (str(value), expires_at)
            return True

    def delete(self, *keys: str) -> int:
        removed = 0
        with self._lock:
            for key in keys:
                if self._strings.pop(key, None) is not None:
                    removed += 1
                if self._zsets.pop(key, None) is not None:
                    removed += 1
        return removed

    def eval(self, script: str, numkeys: int, *keys_and_args: Any) -> Any:
        keys = [str(k) for k in keys_and_args[:numkeys]]
        argv = [str(a) for a in keys_and_args[numkeys:]]
        script_norm = script.strip()

        with self._lock:
            if script_norm == SLIDING_WINDOW_LUA.strip():
                key = keys[0]
                now_ms = int(float(argv[0]))
                window_ms = int(float(argv[1]))
                limit = int(float(argv[2]))
                member = argv[3]

                self._purge_if_expired(key, now_ms)
                members, exp = self._zsets.get(key, ({}, None))
                cutoff = now_ms - window_ms
                members = {m: s for m, s in members.items() if s > cutoff}
                current = len(members)
                if current >= limit:
                    if members:
                        oldest_score = min(members.values())
                        retry_ms = max(1, int((oldest_score + window_ms) - now_ms))
                    else:
                        retry_ms = window_ms
                    if members:
                        self._zsets[key] = (members, exp)
                    else:
                        self._zsets.pop(key, None)
                    return [0, current, retry_ms]

                members[member] = float(now_ms)
                self._zsets[key] = (members, now_ms + window_ms)
                return [1, current + 1, 0]

            if script_norm == IDEMPOTENCY_CLAIM_LUA.strip():
                key = keys[0]
                request_hash = argv[0]
                ttl_ms = int(float(argv[1]))
                pending_value = argv[2]
                now_ms = int(float(argv[3])) if len(argv) > 3 else self._now_ms()

                existing = self.get(key, _now_ms=now_ms)
                if existing is None:
                    self.set(key, pending_value, px=ttl_ms, _now_ms=now_ms)
                    return ["NEW", ""]
                if ":" not in existing:
                    return ["CONFLICT", existing]
                saved_hash, saved_state = existing.split(":", 1)
                if saved_hash != request_hash:
                    return ["CONFLICT", saved_state]
                return ["REPLAY", saved_state]

            if script_norm == IDEMPOTENCY_COMPLETE_LUA.strip():
                key = keys[0]
                request_hash = argv[0]
                final_value = argv[1]
                ttl_ms = int(float(argv[2]))
                now_ms = int(float(argv[3])) if len(argv) > 3 else self._now_ms()

                existing = self.get(key, _now_ms=now_ms)
                if existing is not None and ":" in existing:
                    saved_hash, _ = existing.split(":", 1)
                    if saved_hash != request_hash:
                        return 0
                self.set(key, final_value, px=ttl_ms, _now_ms=now_ms)
                return 1

            if script_norm == IDEMPOTENCY_RELEASE_LUA.strip():
                key = keys[0]
                expected = argv[0]
                now_ms = int(float(argv[1])) if len(argv) > 1 else self._now_ms()

                existing = self.get(key, _now_ms=now_ms)
                if existing == expected:
                    return self.delete(key)
                return 0

        raise NotImplementedError("Unsupported Lua script in InMemoryRedisClient")


class RedisGuard:
    """Production Redis guard executing Lua rate-limits, debounce, idempotency, and error cache."""

    def __init__(
        self,
        client: redis.Redis | InMemoryRedisClient | None = None,
        *,
        prefix: str = "guanwei",
        is_external_redis: bool = False,
    ) -> None:
        self._client = client if client is not None else InMemoryRedisClient()
        self.prefix = prefix.strip(":") or "guanwei"
        self.is_external_redis = is_external_redis

    @classmethod
    def from_url(
        cls,
        redis_url: str | None = None,
        *,
        prefix: str = "guanwei",
        strict: bool = False,
        connect_timeout: float = 1.5,
    ) -> RedisGuard:
        url = (redis_url if redis_url is not None else get_redis_url()) or ""
        url = url.strip()
        if not url:
            if strict:
                raise ValueError("REDIS_URL is required when strict=True")
            return cls(InMemoryRedisClient(), prefix=prefix, is_external_redis=False)

        real_client = redis.Redis.from_url(
            url,
            decode_responses=True,
            socket_connect_timeout=connect_timeout,
            socket_timeout=connect_timeout,
        )
        try:
            real_client.ping()
        except redis.RedisError:
            if strict:
                raise
            return cls(InMemoryRedisClient(), prefix=prefix, is_external_redis=False)
        return cls(real_client, prefix=prefix, is_external_redis=True)

    def _key(self, category: str, identifier: str) -> str:
        digest = hashlib.sha256(identifier.encode("utf-8")).hexdigest()[:40]
        return f"{self.prefix}:{category}:{digest}"

    def allow_sliding_window(
        self,
        scope: str,
        *,
        limit: int,
        window_ms: int = 60_000,
        now_ms: int | None = None,
    ) -> SlidingWindowDecision:
        """Atomically evaluate and record an admission request in a sliding millisecond window."""
        if not scope or not scope.strip():
            raise ValueError("Sliding window scope must be non-empty")
        if window_ms <= 0:
            raise ValueError("window_ms must be positive")
        if limit < 0:
            raise ValueError("limit must be non-negative")

        ts_ms = int(round(time.time() * 1000)) if now_ms is None else int(now_ms)
        member = f"{ts_ms}:{uuid4().hex[:12]}"
        key = self._key("ratelimit", scope)
        raw = self._client.eval(SLIDING_WINDOW_LUA, 1, key, ts_ms, int(window_ms), int(limit), member)
        allowed_flag, count, retry_ms = int(raw[0]), int(raw[1]), int(raw[2])
        return SlidingWindowDecision(
            allowed=bool(allowed_flag == 1),
            current_count=count,
            retry_after_ms=retry_ms,
        )

    def debounce_alert(
        self,
        target: str,
        fingerprint: str,
        *,
        ttl_seconds: int = DEFAULT_ALERT_DEBOUNCE_SECONDS,
        now_ms: int | None = None,
    ) -> bool:
        """Suppress storm of identical alerts using atomic Redis SET NX EX.

        Returns True when the alert is admitted (first occurrence within TTL),
        or False when suppressed as a duplicate within the debounce window.
        """
        if not target or not target.strip():
            raise ValueError("Alert target must be non-empty")
        ttl = max(1, int(ttl_seconds))
        sig = normalize_error_signature(fingerprint)
        key = self._key("debounce", f"{target.strip()}:{sig}")
        ts_ms = int(round(time.time() * 1000)) if now_ms is None else int(now_ms)
        payload = json.dumps({"target": target.strip(), "ts_ms": ts_ms}, ensure_ascii=False)
        if isinstance(self._client, InMemoryRedisClient):
            return bool(self._client.set(key, payload, nx=True, ex=ttl, _now_ms=ts_ms))
        return bool(self._client.set(key, payload, nx=True, ex=ttl))

    def claim_idempotency(
        self,
        scope: str,
        idempotency_key: str,
        request_hash_hex: str,
        *,
        ttl_seconds: int = DEFAULT_IDEMPOTENCY_TTL_SECONDS,
        now_ms: int | None = None,
    ) -> IdempotencyDecision:
        """Atomically claim an Idempotency-Key or detect replay/conflict."""
        if not idempotency_key or not idempotency_key.strip():
            raise ValueError("idempotency_key must be non-empty")
        if not request_hash_hex or ":" in request_hash_hex:
            raise ValueError("request_hash_hex must be a hex digest without ':'")

        ttl_ms = max(1, int(ttl_seconds)) * 1000
        key = self._key("idemp", f"{scope}:{idempotency_key}")
        pending_val = f"{request_hash_hex}:PENDING"
        if isinstance(self._client, InMemoryRedisClient) and now_ms is not None:
            res = self._client.eval(
                IDEMPOTENCY_CLAIM_LUA, 1, key, request_hash_hex, ttl_ms, pending_val, int(now_ms)
            )
        else:
            res = self._client.eval(
                IDEMPOTENCY_CLAIM_LUA, 1, key, request_hash_hex, ttl_ms, pending_val
            )

        status = res[0].decode("utf-8") if isinstance(res[0], bytes) else str(res[0])
        rest = res[1].decode("utf-8") if isinstance(res[1], bytes) else str(res[1])
        if status == "NEW":
            return IdempotencyDecision(status="NEW", task_id=None, in_flight=False)
        if status == "CONFLICT":
            return IdempotencyDecision(status="CONFLICT", task_id=None, in_flight=False)
        if rest.startswith("DONE:"):
            return IdempotencyDecision(status="REPLAY", task_id=rest[5:], in_flight=False)
        return IdempotencyDecision(status="REPLAY", task_id=None, in_flight=True)

    def complete_idempotency(
        self,
        scope: str,
        idempotency_key: str,
        request_hash_hex: str,
        task_id: str,
        *,
        ttl_seconds: int = DEFAULT_IDEMPOTENCY_TTL_SECONDS,
        now_ms: int | None = None,
    ) -> bool:
        """Bind the committed task_id to a claimed Idempotency-Key."""
        ttl_ms = max(1, int(ttl_seconds)) * 1000
        key = self._key("idemp", f"{scope}:{idempotency_key}")
        final_val = f"{request_hash_hex}:DONE:{task_id}"
        if isinstance(self._client, InMemoryRedisClient) and now_ms is not None:
            ok = self._client.eval(
                IDEMPOTENCY_COMPLETE_LUA, 1, key, request_hash_hex, final_val, ttl_ms, int(now_ms)
            )
        else:
            ok = self._client.eval(
                IDEMPOTENCY_COMPLETE_LUA, 1, key, request_hash_hex, final_val, ttl_ms
            )
        return bool(int(ok) == 1)

    def release_idempotency(
        self,
        scope: str,
        idempotency_key: str,
        request_hash_hex: str,
        *,
        now_ms: int | None = None,
    ) -> bool:
        """Release a PENDING Idempotency-Key lock when downstream DB insertion rolls back."""
        key = self._key("idemp", f"{scope}:{idempotency_key}")
        expected = f"{request_hash_hex}:PENDING"
        if isinstance(self._client, InMemoryRedisClient) and now_ms is not None:
            removed = self._client.eval(IDEMPOTENCY_RELEASE_LUA, 1, key, expected, int(now_ms))
        else:
            removed = self._client.eval(IDEMPOTENCY_RELEASE_LUA, 1, key, expected)
        return bool(int(removed) == 1)

    def cache_error_diagnosis(
        self,
        error_text_or_sig: str,
        payload: dict[str, Any],
        *,
        ttl_seconds: int = DEFAULT_ERROR_CACHE_TTL_SECONDS,
        is_signature: bool = False,
        now_ms: int | None = None,
    ) -> str:
        """Cache redacted diagnosis/runbook payload for a recurring error fingerprint."""
        sig = error_text_or_sig if is_signature else normalize_error_signature(error_text_or_sig)
        ttl = max(1, int(ttl_seconds))
        key = self._key("errcache", sig)
        safe_json = json.dumps(redact_data(payload), ensure_ascii=False)
        if isinstance(self._client, InMemoryRedisClient):
            ts_ms = int(round(time.time() * 1000)) if now_ms is None else int(now_ms)
            self._client.set(key, safe_json, ex=ttl, _now_ms=ts_ms)
        else:
            self._client.set(key, safe_json, ex=ttl)
        return sig

    def get_cached_error_diagnosis(
        self,
        error_text_or_sig: str,
        *,
        is_signature: bool = False,
        now_ms: int | None = None,
    ) -> dict[str, Any] | None:
        """Look up cached diagnosis/runbook payload by recurring error fingerprint."""
        sig = error_text_or_sig if is_signature else normalize_error_signature(error_text_or_sig)
        key = self._key("errcache", sig)
        if isinstance(self._client, InMemoryRedisClient):
            ts_ms = int(round(time.time() * 1000)) if now_ms is None else int(now_ms)
            raw = self._client.get(key, _now_ms=ts_ms)
        else:
            raw = self._client.get(key)
        if raw is None:
            return None
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            return None
        return redact_data(parsed) if isinstance(parsed, dict) else None


_guard_lock = threading.Lock()
_cached_url: str | None = None
_cached_guard: RedisGuard | None = None


def get_redis_guard() -> RedisGuard:
    """Return the active RedisGuard singleton, reconnecting automatically if REDIS_URL changes."""
    global _cached_url, _cached_guard
    current_url = os.environ.get("REDIS_URL", "").strip()
    with _guard_lock:
        if _cached_guard is None or _cached_url != current_url:
            _cached_guard = RedisGuard.from_url(current_url or None, strict=False)
            _cached_url = current_url
        return _cached_guard


def reset_redis_guard() -> None:
    """Reset the module-level RedisGuard singleton (useful for isolated unit tests)."""
    global _cached_url, _cached_guard
    with _guard_lock:
        _cached_guard = None
        _cached_url = None
