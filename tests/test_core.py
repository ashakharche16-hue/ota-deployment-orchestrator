"""
Tests for OTA Fleet Deployment Orchestrator.

Covers the three core distributed systems patterns:
1. State Machine — valid/invalid transitions, offline recovery
2. Circuit Breaker — trip, recovery, manual override
3. Idempotency — duplicate detection, command locking
"""

import pytest
from app.core.state_machine import (
    VehicleStateMachine,
    VehicleState,
    StateTransitionError,
)
from app.core.circuit_breaker import CircuitBreaker, CircuitBreakerConfig
from app.core.idempotency import IdempotencyStore


# ── State Machine Tests ──────────────────────────────────────────────


class TestVehicleStateMachine:
    def test_happy_path_transition(self):
        """Vehicle goes through the full update lifecycle."""
        sm = VehicleStateMachine("VIN-001")
        assert sm.current_state == VehicleState.IDLE

        sm.transition(VehicleState.QUEUED, "Campaign started")
        sm.transition(VehicleState.DOWNLOADING, "Download started")
        sm.transition(VehicleState.VERIFYING, "Download complete")
        sm.transition(VehicleState.INSTALLING, "Checksum valid")
        sm.transition(VehicleState.UPDATED, "Install complete")

        assert sm.current_state == VehicleState.UPDATED
        assert len(sm.history) == 5

    def test_invalid_transition_raises(self):
        """Cannot skip states (e.g., IDLE → INSTALLING)."""
        sm = VehicleStateMachine("VIN-002")
        with pytest.raises(StateTransitionError) as exc_info:
            sm.transition(VehicleState.INSTALLING, "Skipping states")
        assert "Invalid transition" in str(exc_info.value)

    def test_offline_recovery_resumes_at_correct_state(self):
        """Vehicle that goes offline during download resumes downloading."""
        sm = VehicleStateMachine("VIN-003")
        sm.transition(VehicleState.QUEUED, "Queued")
        sm.transition(VehicleState.DOWNLOADING, "Downloading")
        sm.download_progress = 45.0

        # Vehicle goes offline
        sm.transition(VehicleState.OFFLINE, "Connection lost")
        assert sm.current_state == VehicleState.OFFLINE

        # Vehicle reconnects
        transition = sm.recover_from_offline()
        assert transition is not None
        assert sm.current_state == VehicleState.DOWNLOADING
        assert sm.download_progress == 45.0  # Progress preserved

    def test_max_retries_enforced(self):
        """Vehicle cannot retry more than MAX_RETRIES times."""
        sm = VehicleStateMachine("VIN-004")
        sm.transition(VehicleState.QUEUED, "Queued")
        sm.transition(VehicleState.DOWNLOADING, "Downloading")
        sm.transition(VehicleState.FAILED, "Error")

        # Retry 3 times (the max)
        for i in range(3):
            sm.transition(VehicleState.RETRYING, f"Retry {i+1}")
            sm.transition(VehicleState.DOWNLOADING, "Restarting")
            sm.transition(VehicleState.FAILED, "Error again")

        # 4th retry should fail
        with pytest.raises(StateTransitionError):
            sm.transition(VehicleState.RETRYING, "Should not work")

        assert sm.retry_count == 3

    def test_updated_is_terminal(self):
        """Once updated, no further transitions are possible."""
        sm = VehicleStateMachine("VIN-005")
        sm.transition(VehicleState.QUEUED, "Q")
        sm.transition(VehicleState.DOWNLOADING, "D")
        sm.transition(VehicleState.VERIFYING, "V")
        sm.transition(VehicleState.INSTALLING, "I")
        sm.transition(VehicleState.UPDATED, "Done")

        with pytest.raises(StateTransitionError):
            sm.transition(VehicleState.IDLE, "Reset")

    def test_rollback_from_failed(self):
        """Failed vehicle can be rolled back to idle."""
        sm = VehicleStateMachine("VIN-006")
        sm.transition(VehicleState.QUEUED, "Q")
        sm.transition(VehicleState.DOWNLOADING, "D")
        sm.transition(VehicleState.FAILED, "Error")
        sm.transition(VehicleState.ROLLBACK, "Rolling back")
        sm.transition(VehicleState.IDLE, "Rollback complete")

        assert sm.current_state == VehicleState.IDLE


# ── Circuit Breaker Tests ────────────────────────────────────────────


class TestCircuitBreaker:
    def test_allows_requests_when_closed(self):
        """Breaker starts closed and allows requests."""
        cb = CircuitBreaker()
        assert cb.allow_request() is True

    def test_trips_on_high_failure_rate(self):
        """Breaker opens when failure rate exceeds threshold."""
        config = CircuitBreakerConfig(
            failure_threshold=0.20,
            window_size=20,
            min_samples=10,
        )
        cb = CircuitBreaker(config=config)

        # Record 8 successes and 3 failures (27% failure rate > 20%)
        for i in range(8):
            cb.record_success(f"v{i}")
        for i in range(3):
            cb.record_failure(f"vf{i}", "checksum_error")

        assert cb.state.value == "open"
        assert cb.allow_request() is False

    def test_does_not_trip_below_threshold(self):
        """Breaker stays closed when failure rate is below threshold."""
        config = CircuitBreakerConfig(
            failure_threshold=0.20,
            window_size=20,
            min_samples=10,
        )
        cb = CircuitBreaker(config=config)

        for i in range(9):
            cb.record_success(f"v{i}")
        cb.record_failure("vf0", "error")  # 10% failure rate < 20%

        assert cb.state.value == "closed"

    def test_needs_minimum_samples(self):
        """Breaker doesn't evaluate until min_samples are collected."""
        config = CircuitBreakerConfig(min_samples=10)
        cb = CircuitBreaker(config=config)

        # All failures but only 5 samples — shouldn't trip
        for i in range(5):
            cb.record_failure(f"v{i}", "error")

        assert cb.state.value == "closed"

    def test_manual_override(self):
        """Operator can force-open and force-close the breaker."""
        cb = CircuitBreaker()
        cb.force_open("Emergency halt")
        assert cb.state.value == "open"
        assert cb.allow_request() is False

        cb.force_close()
        assert cb.state.value == "closed"
        assert cb.allow_request() is True


# ── Idempotency Store Tests ──────────────────────────────────────────


class TestIdempotencyStore:
    def test_new_command_returns_none(self):
        """First time seeing a command_id returns None."""
        store = IdempotencyStore()
        assert store.check("cmd-001") is None

    def test_duplicate_command_returns_cached(self):
        """Second request with same command_id returns cached result."""
        store = IdempotencyStore()
        store.lock("cmd-001", "VIN-001", "update")
        store.complete("cmd-001", {"state": "updated"})

        result = store.check("cmd-001")
        assert result is not None
        assert result.result == {"state": "updated"}

    def test_lock_prevents_double_processing(self):
        """Cannot lock the same command_id twice."""
        store = IdempotencyStore()
        assert store.lock("cmd-001", "VIN-001", "update") is True
        assert store.lock("cmd-001", "VIN-001", "update") is False

    def test_deterministic_command_id(self):
        """Same inputs always produce the same command_id."""
        id1 = IdempotencyStore.generate_command_id("VIN-001", "camp-1", "2.5.0")
        id2 = IdempotencyStore.generate_command_id("VIN-001", "camp-1", "2.5.0")
        assert id1 == id2

        # Different inputs produce different IDs
        id3 = IdempotencyStore.generate_command_id("VIN-002", "camp-1", "2.5.0")
        assert id1 != id3

    def test_failed_command_stored(self):
        """Failed commands are recorded so they can be retried."""
        store = IdempotencyStore()
        store.lock("cmd-fail", "VIN-001", "update")
        store.fail("cmd-fail", {"error": "timeout"})

        result = store.check("cmd-fail")
        assert result.status.value == "failed"
        assert result.result == {"error": "timeout"}


# ── API Integration Test ─────────────────────────────────────────────


class TestAPIIntegration:
    """Tests the full workflow through the deployment engine."""

    def test_full_campaign_lifecycle(self):
        from app.services.deployment_engine import (
            DeploymentEngine,
            CampaignConfig,
            DeploymentStrategy,
        )

        engine = DeploymentEngine()

        # Register fleet
        for i in range(10):
            engine.register_vehicle(f"VIN-{i:03d}")

        # Create and start campaign
        config = CampaignConfig(
            target_version="2.5.0",
            source_version="2.4.1",
            strategy=DeploymentStrategy.ROLLING,
            batch_size=3,
        )
        campaign = engine.create_campaign(config)
        engine.start_campaign(campaign.id)

        # Verify vehicles were queued
        queued = [
            v for v in engine.vehicles.values()
            if v.current_state == VehicleState.QUEUED
        ]
        assert len(queued) == 3  # Rolling batch of 3

        # Process updates for queued vehicles
        for v in queued:
            result = engine.process_vehicle_update(v.vehicle_id, campaign.id)
            assert result["state"] == "downloading"

        # Verify audit log has entries
        assert len(engine.audit_log) > 0
        events = [e["event"] for e in engine.audit_log]
        assert "campaign_created" in events
        assert "campaign_started" in events

    def test_vehicle_reconnect_workflow(self):
        from app.services.deployment_engine import DeploymentEngine

        engine = DeploymentEngine()
        vehicle = engine.register_vehicle("VIN-RECONNECT")

        # Simulate: queued → downloading → offline
        vehicle.transition(VehicleState.QUEUED, "Queued")
        vehicle.transition(VehicleState.DOWNLOADING, "Downloading")
        vehicle.download_progress = 60.0
        vehicle.transition(VehicleState.OFFLINE, "Lost connection")

        # Reconnect
        result = engine.handle_vehicle_reconnect("VIN-RECONNECT")
        assert result is not None
        assert result["recovered_to"] == "downloading"
        assert result["download_progress"] == 60.0
