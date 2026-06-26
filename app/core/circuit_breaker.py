"""
Circuit Breaker for OTA Deployments

Monitors the failure rate during a deployment campaign and automatically
trips (halts all pending updates) when the rate exceeds a threshold.

This prevents a bad firmware version from bricking an entire fleet.
The breaker uses a sliding window to avoid reacting to isolated failures
while still catching systemic issues quickly.

States:
    CLOSED  → Normal operation. Updates proceed.
    OPEN    → Tripped. All new updates are blocked.
    HALF_OPEN → Testing. A small batch is allowed through to verify recovery.
"""

import time
from enum import Enum
from collections import deque
from dataclasses import dataclass, field
from typing import Optional

import structlog

logger = structlog.get_logger()


class BreakerState(str, Enum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


@dataclass
class CircuitBreakerConfig:
    """Configuration for the circuit breaker."""

    failure_threshold: float = 0.15          # Trip at 15% failure rate
    window_size: int = 50                     # Evaluate over last 50 results
    min_samples: int = 10                     # Need at least 10 results before evaluating
    recovery_timeout_seconds: float = 300.0   # Wait 5 min before testing (half-open)
    half_open_max_calls: int = 5              # Allow 5 test updates in half-open state
    consecutive_success_to_close: int = 5     # Need 5 consecutive successes to re-close


@dataclass
class CircuitBreaker:
    """
    Monitors deployment outcomes and trips when failure rate is too high.

    Usage:
        breaker = CircuitBreaker()

        # Before sending an update
        if not breaker.allow_request():
            log.warning("Circuit breaker is open — halting updates")
            return

        # After update completes
        breaker.record_success(vehicle_id)
        # or
        breaker.record_failure(vehicle_id, "checksum_mismatch")
    """

    config: CircuitBreakerConfig = field(default_factory=CircuitBreakerConfig)
    state: BreakerState = BreakerState.CLOSED
    _results: deque = field(default_factory=lambda: deque(maxlen=50))
    _last_failure_time: float = 0.0
    _half_open_calls: int = 0
    _consecutive_successes: int = 0
    _trip_count: int = 0
    _trip_reason: Optional[str] = None

    def allow_request(self) -> bool:
        """Check if a new update request should be allowed through."""
        if self.state == BreakerState.CLOSED:
            return True

        if self.state == BreakerState.OPEN:
            # Check if recovery timeout has elapsed
            elapsed = time.time() - self._last_failure_time
            if elapsed >= self.config.recovery_timeout_seconds:
                self._transition_to_half_open()
                return True
            return False

        if self.state == BreakerState.HALF_OPEN:
            if self._half_open_calls < self.config.half_open_max_calls:
                self._half_open_calls += 1
                return True
            return False

        return False

    def record_success(self, vehicle_id: str) -> None:
        """Record a successful update."""
        self._results.append(True)
        self._consecutive_successes += 1

        if self.state == BreakerState.HALF_OPEN:
            if self._consecutive_successes >= self.config.consecutive_success_to_close:
                self._transition_to_closed()
                logger.info(
                    "circuit_breaker_recovered",
                    vehicle_id=vehicle_id,
                    message="Circuit breaker re-closed after successful recovery",
                )

    def record_failure(self, vehicle_id: str, error: str) -> None:
        """Record a failed update. May trip the breaker."""
        self._results.append(False)
        self._consecutive_successes = 0
        self._last_failure_time = time.time()

        if self.state == BreakerState.HALF_OPEN:
            # Any failure in half-open immediately re-trips
            self._transition_to_open(
                f"Failed during recovery test: {error} (vehicle {vehicle_id})"
            )
            logger.warning(
                "circuit_breaker_re_tripped",
                vehicle_id=vehicle_id,
                error=error,
            )
            return

        # Check if we should trip
        if len(self._results) >= self.config.min_samples:
            failure_rate = self._calculate_failure_rate()
            if failure_rate >= self.config.failure_threshold:
                self._transition_to_open(
                    f"Failure rate {failure_rate:.1%} exceeded threshold "
                    f"{self.config.failure_threshold:.1%} "
                    f"(last failure: {error} on vehicle {vehicle_id})"
                )
                logger.error(
                    "circuit_breaker_tripped",
                    failure_rate=round(failure_rate, 3),
                    threshold=self.config.failure_threshold,
                    vehicle_id=vehicle_id,
                    error=error,
                    trip_count=self._trip_count,
                )

    def force_open(self, reason: str) -> None:
        """Manually trip the breaker (e.g., operator override)."""
        self._transition_to_open(f"Manual trip: {reason}")

    def force_close(self) -> None:
        """Manually reset the breaker (e.g., after deploying a fix)."""
        self._transition_to_closed()

    def _calculate_failure_rate(self) -> float:
        if not self._results:
            return 0.0
        failures = sum(1 for r in self._results if not r)
        return failures / len(self._results)

    def _transition_to_open(self, reason: str) -> None:
        self.state = BreakerState.OPEN
        self._trip_count += 1
        self._trip_reason = reason
        self._last_failure_time = time.time()

    def _transition_to_half_open(self) -> None:
        self.state = BreakerState.HALF_OPEN
        self._half_open_calls = 0
        self._consecutive_successes = 0

    def _transition_to_closed(self) -> None:
        self.state = BreakerState.CLOSED
        self._results.clear()
        self._half_open_calls = 0
        self._trip_reason = None

    def get_status(self) -> dict:
        """Return current breaker status for monitoring dashboards."""
        return {
            "state": self.state.value,
            "failure_rate": round(self._calculate_failure_rate(), 3),
            "threshold": self.config.failure_threshold,
            "samples": len(self._results),
            "min_samples_required": self.config.min_samples,
            "trip_count": self._trip_count,
            "trip_reason": self._trip_reason,
            "recovery_timeout_seconds": self.config.recovery_timeout_seconds,
        }
