"""Small dependency-free resilience helpers for remote data sources."""

from __future__ import annotations

import threading
import time
from typing import Optional


class DataSourceError(RuntimeError):
    def __init__(
        self,
        error_type: str,
        message: str,
        *,
        retryable: bool = False,
        status_code: Optional[int] = None,
    ):
        super().__init__(message)
        self.error_type = error_type
        self.retryable = retryable
        self.status_code = status_code


class CircuitOpenError(DataSourceError):
    def __init__(self, message: str = "Data-source circuit breaker is open"):
        super().__init__("circuit_open", message)


class CircuitBreaker:
    """A thread-safe consecutive-failure circuit breaker."""

    def __init__(
        self,
        *,
        failure_threshold: int = 3,
        recovery_seconds: float = 30,
    ):
        self.failure_threshold = max(1, failure_threshold)
        self.recovery_seconds = max(0.1, recovery_seconds)
        self._failures = 0
        self._opened_at: Optional[float] = None
        self._lock = threading.Lock()

    def before_call(self) -> None:
        with self._lock:
            if self._opened_at is None:
                return
            elapsed = time.monotonic() - self._opened_at
            if elapsed < self.recovery_seconds:
                remaining = self.recovery_seconds - elapsed
                raise CircuitOpenError(
                    f"Data-source circuit breaker is open for "
                    f"{remaining:.1f}s"
                )
            # Half-open: allow one probe and immediately reopen on failure.
            self._opened_at = None
            self._failures = self.failure_threshold

    def record_success(self) -> None:
        with self._lock:
            self._failures = 0
            self._opened_at = None

    def record_failure(self) -> None:
        with self._lock:
            self._failures += 1
            if self._failures >= self.failure_threshold:
                self._opened_at = time.monotonic()


def retry_delay(attempt: int, base_seconds: float = 0.25) -> float:
    return min(2.0, base_seconds * (2 ** max(0, attempt)))


_BREAKERS = {}
_BREAKERS_LOCK = threading.Lock()


def shared_circuit_breaker(
    key: str,
    *,
    failure_threshold: int,
    recovery_seconds: float,
) -> CircuitBreaker:
    with _BREAKERS_LOCK:
        breaker = _BREAKERS.get(key)
        if breaker is None:
            breaker = CircuitBreaker(
                failure_threshold=failure_threshold,
                recovery_seconds=recovery_seconds,
            )
            _BREAKERS[key] = breaker
        else:
            breaker.failure_threshold = failure_threshold
            breaker.recovery_seconds = recovery_seconds
        return breaker
