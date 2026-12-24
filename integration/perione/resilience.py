"""Fault tolerance primitives for PeriOne: Circuit Breaker, Singleflight Lock, Jitter Backoff, Secret Scrubber."""
import random
import re
import time
import uuid
from contextlib import contextmanager
from typing import Any

from django.conf import settings
from django.core.cache import cache

SENSITIVE_KEY_PATTERN = re.compile(
    r'(password|secret|token|client_secret|auth[-_]?token|authorization)',
    re.IGNORECASE,
)


class CircuitBreakerOpenError(Exception):
    """Raised when a downstream service circuit breaker is OPEN."""

    def __init__(self, service: str, retry_after: int):
        super().__init__(f'PeriOne {service} service is temporarily unavailable. Retry after {retry_after}s.')
        self.service = service
        self.retry_after = retry_after


class ServiceCircuitBreaker:
    """
    Cache-backed Circuit Breaker isolating `eway` and `einvoice` (Bulkhead pattern).
    States: CLOSED -> OPEN (after N consecutive failures/timeouts) -> HALF-OPEN (after recovery TTL).
    """

    def __init__(self, service: str):
        self.service = service
        self.failure_threshold = int(getattr(settings, 'PERIONE_CB_FAILURE_THRESHOLD', 5))
        self.recovery_seconds = int(getattr(settings, 'PERIONE_CB_RECOVERY_SECONDS', 30))
        self.fail_key = f'perione:cb:{service}:failures'
        self.open_until_key = f'perione:cb:{service}:open_until'
        self.half_open_key = f'perione:cb:{service}:half_open'

    def before_call(self) -> None:
        open_until = cache.get(self.open_until_key)
        if open_until is not None:
            now = time.time()
            if open_until > now:
                remaining = max(1, int(open_until - now))
                raise CircuitBreakerOpenError(self.service, remaining)
            # Recovery window elapsed: allow only ONE probe request (HALF-OPEN gate)
            if not cache.add(self.half_open_key, 1, timeout=10):
                raise CircuitBreakerOpenError(self.service, 5)

    def record_success(self) -> None:
        cache.delete_many([self.fail_key, self.open_until_key, self.half_open_key])

    def record_failure(self) -> None:
        try:
            failures = cache.incr(self.fail_key)
        except ValueError:
            cache.set(self.fail_key, 1, timeout=max(60, self.recovery_seconds * 2))
            failures = 1
        if failures >= self.failure_threshold:
            cache.set(
                self.open_until_key,
                time.time() + self.recovery_seconds,
                timeout=self.recovery_seconds,
            )


@contextmanager
def singleflight_lock(key: str, ttl_seconds: int = 10, wait_timeout: float = 3.0):
    """
    Cache-backed singleflight lock to prevent thundering herd token refreshes.
    Yields True if this caller acquired the lock, False if another caller held it until timeout.
    """
    token = uuid.uuid4().hex
    acquired = cache.add(key, token, timeout=ttl_seconds)
    if acquired:
        try:
            yield True
        finally:
            if cache.get(key) == token:
                cache.delete(key)
        return

    deadline = time.monotonic() + wait_timeout
    while time.monotonic() < deadline:
        time.sleep(0.1)
        if cache.get(key) is None:
            break
    yield False


def backoff_with_jitter(attempt: int, base: float = 0.3, cap: float = 4.0) -> float:
    """Exponential backoff with jitter to scatter concurrent retries."""
    return min(cap, base * (2 ** attempt)) + random.uniform(0.0, 0.25)


def scrub_secrets(value: Any) -> Any:
    """Recursively redact passwords, tokens, and client secrets before persisting/logging."""
    if isinstance(value, dict):
        return {
            k: ('***REDACTED***' if SENSITIVE_KEY_PATTERN.search(str(k)) else scrub_secrets(v))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [scrub_secrets(item) for item in value]
    if isinstance(value, str) and len(value) > 2000:
        return value[:2000] + '...[truncated]'
    return value
