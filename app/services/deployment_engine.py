"""
Deployment Engine

Orchestrates OTA update campaigns across a vehicle fleet using
configurable deployment strategies. Integrates with:

- State Machine: Validates all vehicle state transitions
- Circuit Breaker: Auto-halts on high failure rates
- Idempotency Store: Prevents duplicate update commands
- Audit Logger: Records every action for compliance

Deployment Strategies:
    Canary:    10% → health check → 50% → health check → 100%
    Rolling:   Fixed batch size, one batch at a time
    Blue-Green: Split fleet 50/50, update one half, verify, switch
"""

import uuid
import random
from enum import Enum
from typing import Optional
from datetime import datetime
from dataclasses import dataclass, field

import structlog

from app.core.state_machine import VehicleStateMachine, VehicleState, StateTransitionError
from app.core.circuit_breaker import CircuitBreaker, CircuitBreakerConfig
from app.core.idempotency import IdempotencyStore

logger = structlog.get_logger()


class DeploymentStrategy(str, Enum):
    CANARY = "canary"
    ROLLING = "rolling"
    BLUE_GREEN = "blue_green"


class CampaignStatus(str, Enum):
    CREATED = "created"
    RUNNING = "running"
    PAUSED = "paused"
    COMPLETED = "completed"
    ABORTED = "aborted"
    HALTED_BY_BREAKER = "halted_by_breaker"


@dataclass
class CampaignConfig:
    target_version: str
    source_version: str
    strategy: DeploymentStrategy
    batch_size: int = 5                     # For rolling strategy
    canary_phases: list[float] = field(
        default_factory=lambda: [0.1, 0.5, 1.0]
    )
    failure_threshold: float = 0.15          # Circuit breaker threshold
    max_retries: int = 3
    require_safe_conditions: bool = True     # Only update when vehicle is parked


@dataclass
class Campaign:
    id: str
    config: CampaignConfig
    status: CampaignStatus = CampaignStatus.CREATED
    created_at: str = field(default_factory=lambda: datetime.utcnow().isoformat())
    started_at: Optional[str] = None
    completed_at: Optional[str] = None
    current_phase: int = 0
    vehicles_targeted: int = 0
    vehicles_updated: int = 0
    vehicles_failed: int = 0


class DeploymentEngine:
    """
    Core orchestration engine for OTA update campaigns.

    Manages the full lifecycle:
    1. Campaign creation with strategy selection
    2. Vehicle selection and batching
    3. Update command dispatch with idempotency
    4. Progress monitoring with circuit breaker
    5. Completion, abort, or breaker-halt handling
    """

    def __init__(self):
        self.campaigns: dict[str, Campaign] = {}
        self.vehicles: dict[str, VehicleStateMachine] = {}
        self.circuit_breaker = CircuitBreaker()
        self.idempotency_store = IdempotencyStore()
        self.audit_log: list[dict] = []

    def register_vehicle(self, vehicle_id: str) -> VehicleStateMachine:
        """Register a vehicle in the fleet."""
        if vehicle_id not in self.vehicles:
            self.vehicles[vehicle_id] = VehicleStateMachine(vehicle_id)
        return self.vehicles[vehicle_id]

    def create_campaign(self, config: CampaignConfig) -> Campaign:
        """Create a new deployment campaign."""
        campaign = Campaign(
            id=str(uuid.uuid4())[:8],
            config=config,
        )
        self.campaigns[campaign.id] = campaign

        # Reset circuit breaker for new campaign
        self.circuit_breaker = CircuitBreaker(
            config=CircuitBreakerConfig(
                failure_threshold=config.failure_threshold
            )
        )

        self._audit("campaign_created", {
            "campaign_id": campaign.id,
            "strategy": config.strategy.value,
            "target_version": config.target_version,
            "fleet_size": len(self.vehicles),
        })
        return campaign

    def start_campaign(self, campaign_id: str) -> Campaign:
        """Start executing a campaign."""
        campaign = self.campaigns.get(campaign_id)
        if not campaign:
            raise ValueError(f"Campaign {campaign_id} not found")

        campaign.status = CampaignStatus.RUNNING
        campaign.started_at = datetime.utcnow().isoformat()
        campaign.vehicles_targeted = len(self.vehicles)

        self._audit("campaign_started", {"campaign_id": campaign_id})
        self._execute_next_batch(campaign)
        return campaign

    def pause_campaign(self, campaign_id: str) -> Campaign:
        """Pause an active campaign."""
        campaign = self.campaigns[campaign_id]
        campaign.status = CampaignStatus.PAUSED
        self._audit("campaign_paused", {"campaign_id": campaign_id})
        return campaign

    def abort_campaign(self, campaign_id: str) -> Campaign:
        """Abort a campaign and trigger rollback for in-progress vehicles."""
        campaign = self.campaigns[campaign_id]
        campaign.status = CampaignStatus.ABORTED
        campaign.completed_at = datetime.utcnow().isoformat()

        # Rollback vehicles that haven't completed
        rollback_count = 0
        for vehicle in self.vehicles.values():
            if vehicle.current_state in (
                VehicleState.QUEUED,
                VehicleState.DOWNLOADING,
                VehicleState.VERIFYING,
            ):
                try:
                    # Force back to idle via appropriate path
                    if vehicle.current_state != VehicleState.FAILED:
                        vehicle.current_state = VehicleState.FAILED
                    vehicle.transition(VehicleState.ROLLBACK, "Campaign aborted")
                    vehicle.transition(VehicleState.IDLE, "Rollback complete")
                    rollback_count += 1
                except StateTransitionError:
                    pass

        self._audit("campaign_aborted", {
            "campaign_id": campaign_id,
            "vehicles_rolled_back": rollback_count,
        })
        return campaign

    def process_vehicle_update(
        self, vehicle_id: str, campaign_id: str
    ) -> dict:
        """
        Process a single vehicle's update lifecycle.

        This simulates what would be an async job in production.
        Each call advances the vehicle one step in its state machine.
        """
        vehicle = self.vehicles.get(vehicle_id)
        campaign = self.campaigns.get(campaign_id)
        if not vehicle or not campaign:
            return {"error": "Vehicle or campaign not found"}

        # Check circuit breaker
        if not self.circuit_breaker.allow_request():
            campaign.status = CampaignStatus.HALTED_BY_BREAKER
            self._audit("campaign_halted_by_breaker", {
                "campaign_id": campaign_id,
                "breaker_status": self.circuit_breaker.get_status(),
            })
            return {"status": "blocked_by_circuit_breaker"}

        # Generate idempotent command ID
        command_id = self.idempotency_store.generate_command_id(
            vehicle_id, campaign_id, campaign.config.target_version
        )

        # Check idempotency
        existing = self.idempotency_store.check(command_id)
        if existing and existing.status.value == "completed":
            return {"status": "already_processed", "result": existing.result}

        # Lock the command
        self.idempotency_store.lock(command_id, vehicle_id, "update")

        try:
            result = self._advance_vehicle_state(vehicle, campaign, command_id)
            self.idempotency_store.complete(command_id, result)
            return result
        except Exception as e:
            self.idempotency_store.fail(command_id, {"error": str(e)})
            raise

    def handle_vehicle_reconnect(self, vehicle_id: str) -> Optional[dict]:
        """
        Handle a vehicle coming back online.

        Determines the correct resume point based on where
        the connection was lost and resumes the update.
        """
        vehicle = self.vehicles.get(vehicle_id)
        if not vehicle:
            return None

        if vehicle.current_state != VehicleState.OFFLINE:
            return None

        transition = vehicle.recover_from_offline()
        if transition:
            self._audit("vehicle_recovered", {
                "vehicle_id": vehicle_id,
                "from_state": transition.from_state.value,
                "to_state": transition.to_state.value,
                "download_progress": vehicle.download_progress,
            })
            return {
                "vehicle_id": vehicle_id,
                "recovered_to": transition.to_state.value,
                "download_progress": vehicle.download_progress,
            }
        return None

    def _advance_vehicle_state(
        self,
        vehicle: VehicleStateMachine,
        campaign: Campaign,
        command_id: str,
    ) -> dict:
        """Advance a vehicle through its update state machine."""
        state = vehicle.current_state

        if state == VehicleState.IDLE:
            vehicle.transition(
                VehicleState.QUEUED,
                reason=f"Queued for campaign {campaign.id}",
                command_id=command_id,
            )
            return {"state": "queued"}

        elif state == VehicleState.QUEUED:
            vehicle.transition(
                VehicleState.DOWNLOADING,
                reason="Starting download",
                command_id=command_id,
                metadata={"version": campaign.config.target_version},
            )
            return {"state": "downloading"}

        elif state == VehicleState.DOWNLOADING:
            # Simulate download progress
            vehicle.download_progress += random.uniform(20, 40)
            if vehicle.download_progress >= 100:
                vehicle.download_progress = 100
                vehicle.transition(
                    VehicleState.VERIFYING,
                    reason="Download complete, verifying checksum",
                    command_id=command_id,
                )
                return {"state": "verifying", "progress": 100}
            return {"state": "downloading", "progress": round(vehicle.download_progress, 1)}

        elif state == VehicleState.VERIFYING:
            # Simulate checksum verification
            vehicle.transition(
                VehicleState.INSTALLING,
                reason="Checksum verified, starting installation",
                command_id=command_id,
            )
            return {"state": "installing"}

        elif state == VehicleState.INSTALLING:
            vehicle.install_progress += random.uniform(25, 50)
            if vehicle.install_progress >= 100:
                # Simulate occasional failures
                if random.random() < 0.1:
                    vehicle.transition(
                        VehicleState.FAILED,
                        reason="Installation failed: corrupted package",
                        command_id=command_id,
                        metadata={"error_code": "INSTALL_CORRUPT"},
                    )
                    self.circuit_breaker.record_failure(
                        vehicle.vehicle_id, "INSTALL_CORRUPT"
                    )
                    campaign.vehicles_failed += 1
                    return {"state": "failed", "error": "INSTALL_CORRUPT"}
                else:
                    vehicle.transition(
                        VehicleState.UPDATED,
                        reason="Update installed successfully",
                        command_id=command_id,
                        metadata={"version": campaign.config.target_version},
                    )
                    self.circuit_breaker.record_success(vehicle.vehicle_id)
                    campaign.vehicles_updated += 1
                    return {"state": "updated"}
            return {"state": "installing", "progress": round(vehicle.install_progress, 1)}

        elif state == VehicleState.FAILED:
            if vehicle.can_retry:
                vehicle.transition(
                    VehicleState.RETRYING,
                    reason=f"Retry attempt {vehicle.retry_count + 1}",
                    command_id=command_id,
                )
                vehicle.transition(
                    VehicleState.DOWNLOADING,
                    reason="Restarting download for retry",
                    command_id=command_id,
                )
                vehicle.download_progress = 0
                vehicle.install_progress = 0
                return {"state": "retrying", "attempt": vehicle.retry_count}
            else:
                return {"state": "failed", "reason": "max_retries_exceeded"}

        return {"state": vehicle.current_state.value}

    def _execute_next_batch(self, campaign: Campaign) -> list[str]:
        """Select the next batch of vehicles based on deployment strategy."""
        idle_vehicles = [
            v for v in self.vehicles.values()
            if v.current_state == VehicleState.IDLE
        ]

        if not idle_vehicles:
            return []

        strategy = campaign.config.strategy
        batch = []

        if strategy == DeploymentStrategy.CANARY:
            phases = campaign.config.canary_phases
            phase_idx = min(campaign.current_phase, len(phases) - 1)
            pct = phases[phase_idx]
            count = max(1, int(len(self.vehicles) * pct * 0.3))
            batch = idle_vehicles[:count]
            campaign.current_phase += 1

        elif strategy == DeploymentStrategy.ROLLING:
            batch = idle_vehicles[: campaign.config.batch_size]

        elif strategy == DeploymentStrategy.BLUE_GREEN:
            half = max(1, len(idle_vehicles) // 2)
            batch = idle_vehicles[:half]

        # Queue selected vehicles
        for vehicle in batch:
            try:
                vehicle.transition(
                    VehicleState.QUEUED,
                    reason=f"Selected for {strategy.value} deployment",
                )
            except StateTransitionError:
                pass

        self._audit("batch_queued", {
            "campaign_id": campaign.id,
            "strategy": strategy.value,
            "batch_size": len(batch),
            "phase": campaign.current_phase,
        })

        return [v.vehicle_id for v in batch]

    def get_campaign_progress(self, campaign_id: str) -> dict:
        """Get detailed progress for a campaign."""
        campaign = self.campaigns.get(campaign_id)
        if not campaign:
            return {"error": "Campaign not found"}

        state_counts: dict[str, int] = {}
        for vehicle in self.vehicles.values():
            s = vehicle.current_state.value
            state_counts[s] = state_counts.get(s, 0) + 1

        total = len(self.vehicles)
        updated = state_counts.get("updated", 0)

        return {
            "campaign_id": campaign.id,
            "status": campaign.status.value,
            "strategy": campaign.config.strategy.value,
            "target_version": campaign.config.target_version,
            "progress_pct": round((updated / total * 100) if total > 0 else 0, 1),
            "vehicles": {
                "total": total,
                "by_state": state_counts,
            },
            "circuit_breaker": self.circuit_breaker.get_status(),
            "started_at": campaign.started_at,
        }

    def _audit(self, event: str, data: dict) -> None:
        """Append to immutable audit log."""
        entry = {
            "timestamp": datetime.utcnow().isoformat(),
            "event": event,
            **data,
        }
        self.audit_log.append(entry)
        logger.info(event, **data)
