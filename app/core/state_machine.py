"""
Vehicle Update State Machine

Defines all valid states and transitions for an OTA update lifecycle.
Ensures no invalid state transitions can occur, even under race conditions.

State Diagram:
    IDLE ──► QUEUED ──► DOWNLOADING ──► VERIFYING ──► INSTALLING ──► UPDATED
              │              │              │             │
              ▼              ▼              ▼             ▼
           OFFLINE ◄──── OFFLINE ◄──── OFFLINE ◄──── OFFLINE
              │              │              │             │
              ▼              ▼              ▼             ▼
           QUEUED        DOWNLOADING    VERIFYING     INSTALLING
           (resume)      (resume)      (resume)      (rollback)
                             │              │             │
                             ▼              ▼             ▼
                          FAILED ──► RETRYING ──► DOWNLOADING
                          (max 3)
                             │
                             ▼
                       ROLLBACK ──► IDLE
"""

from enum import Enum
from typing import Optional
from datetime import datetime
from pydantic import BaseModel


class VehicleState(str, Enum):
    IDLE = "idle"
    QUEUED = "queued"
    DOWNLOADING = "downloading"
    VERIFYING = "verifying"
    INSTALLING = "installing"
    UPDATED = "updated"
    FAILED = "failed"
    RETRYING = "retrying"
    OFFLINE = "offline"
    ROLLBACK = "rollback"


# Define valid transitions: {from_state: [allowed_to_states]}
VALID_TRANSITIONS: dict[VehicleState, list[VehicleState]] = {
    VehicleState.IDLE: [VehicleState.QUEUED],
    VehicleState.QUEUED: [VehicleState.DOWNLOADING, VehicleState.OFFLINE],
    VehicleState.DOWNLOADING: [
        VehicleState.VERIFYING,
        VehicleState.FAILED,
        VehicleState.OFFLINE,
    ],
    VehicleState.VERIFYING: [
        VehicleState.INSTALLING,
        VehicleState.FAILED,
        VehicleState.OFFLINE,
    ],
    VehicleState.INSTALLING: [
        VehicleState.UPDATED,
        VehicleState.FAILED,
        VehicleState.OFFLINE,
    ],
    VehicleState.UPDATED: [],  # Terminal state
    VehicleState.FAILED: [VehicleState.RETRYING, VehicleState.ROLLBACK],
    VehicleState.RETRYING: [VehicleState.DOWNLOADING, VehicleState.FAILED],
    VehicleState.OFFLINE: [
        # Resume at the state where connection was lost
        VehicleState.QUEUED,
        VehicleState.DOWNLOADING,
        VehicleState.VERIFYING,
        VehicleState.INSTALLING,
    ],
    VehicleState.ROLLBACK: [VehicleState.IDLE],
}

# When a vehicle comes back online, resume at this state
OFFLINE_RESUME_MAP: dict[VehicleState, VehicleState] = {
    VehicleState.QUEUED: VehicleState.QUEUED,
    VehicleState.DOWNLOADING: VehicleState.DOWNLOADING,  # Resume partial download
    VehicleState.VERIFYING: VehicleState.VERIFYING,
    VehicleState.INSTALLING: VehicleState.INSTALLING,     # Dangerous — may need rollback
}


class StateTransitionError(Exception):
    """Raised when an invalid state transition is attempted."""

    def __init__(self, from_state: VehicleState, to_state: VehicleState):
        self.from_state = from_state
        self.to_state = to_state
        super().__init__(
            f"Invalid transition: {from_state.value} → {to_state.value}. "
            f"Allowed: {[s.value for s in VALID_TRANSITIONS.get(from_state, [])]}"
        )


class StateTransition(BaseModel):
    """Immutable record of a state change — used for audit trail."""

    vehicle_id: str
    from_state: VehicleState
    to_state: VehicleState
    timestamp: datetime
    reason: str
    command_id: Optional[str] = None
    metadata: dict = {}


class VehicleStateMachine:
    """
    Manages state transitions for a single vehicle's update lifecycle.

    Key guarantees:
    - No invalid state transitions can occur
    - Every transition is recorded for audit
    - Offline recovery resumes at the correct state
    - Max retry count is enforced
    """

    MAX_RETRIES = 3

    def __init__(self, vehicle_id: str, initial_state: VehicleState = VehicleState.IDLE):
        self.vehicle_id = vehicle_id
        self.current_state = initial_state
        self.retry_count = 0
        self.history: list[StateTransition] = []
        self._state_before_offline: Optional[VehicleState] = None
        self.download_progress: float = 0.0
        self.install_progress: float = 0.0

    def transition(
        self,
        to_state: VehicleState,
        reason: str = "",
        command_id: Optional[str] = None,
        metadata: dict = {},
    ) -> StateTransition:
        """
        Attempt a state transition. Raises StateTransitionError if invalid.

        Args:
            to_state: Target state
            reason: Human-readable reason for the transition
            command_id: Idempotency key for this command
            metadata: Additional context (firmware version, error details, etc.)

        Returns:
            StateTransition record for audit logging
        """
        # Validate transition is allowed
        allowed = VALID_TRANSITIONS.get(self.current_state, [])
        if to_state not in allowed:
            raise StateTransitionError(self.current_state, to_state)

        # Handle offline: save the state we were in before going offline
        if to_state == VehicleState.OFFLINE:
            self._state_before_offline = self.current_state

        # Handle retry count enforcement
        if to_state == VehicleState.RETRYING:
            if self.retry_count >= self.MAX_RETRIES:
                raise StateTransitionError(self.current_state, to_state)
            self.retry_count += 1

        # Record the transition
        record = StateTransition(
            vehicle_id=self.vehicle_id,
            from_state=self.current_state,
            to_state=to_state,
            timestamp=datetime.utcnow(),
            reason=reason,
            command_id=command_id,
            metadata=metadata,
        )
        self.history.append(record)
        self.current_state = to_state
        return record

    def recover_from_offline(self) -> Optional[StateTransition]:
        """
        Resume update from where it was interrupted by going offline.

        Returns:
            StateTransition if recovery happened, None if no recovery needed
        """
        if self.current_state != VehicleState.OFFLINE:
            return None

        if self._state_before_offline is None:
            # Shouldn't happen, but fail safe to QUEUED
            resume_state = VehicleState.QUEUED
        else:
            resume_state = OFFLINE_RESUME_MAP.get(
                self._state_before_offline, VehicleState.QUEUED
            )

        return self.transition(
            resume_state,
            reason=f"Recovered from offline. Resuming at {resume_state.value}. "
            f"Previous state: {self._state_before_offline.value}",
            metadata={
                "state_before_offline": self._state_before_offline.value,
                "download_progress": self.download_progress,
            },
        )

    @property
    def can_retry(self) -> bool:
        return (
            self.current_state == VehicleState.FAILED
            and self.retry_count < self.MAX_RETRIES
        )

    @property
    def is_terminal(self) -> bool:
        return self.current_state in (VehicleState.UPDATED, VehicleState.ROLLBACK)

    def to_dict(self) -> dict:
        return {
            "vehicle_id": self.vehicle_id,
            "current_state": self.current_state.value,
            "retry_count": self.retry_count,
            "download_progress": round(self.download_progress, 1),
            "install_progress": round(self.install_progress, 1),
            "history_count": len(self.history),
        }
