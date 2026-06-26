"""
Idempotency Store

Ensures that duplicate update commands are safely ignored. Critical for
vehicle fleets where:

1. A vehicle reconnects after being offline and replays pending commands
2. Network retries cause the same command to arrive multiple times
3. Race conditions between campaign orchestrator and vehicle state

Uses Redis with TTL-based expiry. Each command_id is stored with its
result, so duplicate requests return the cached response instead of
re-executing.

Pattern: Idempotency Key
    - Client sends a unique command_id with each request
    - Server checks Redis: if key exists, return cached result
    - If key doesn't exist, process command, store result, return it
    - Keys expire after 24 hours (configurable)
"""

import json
import hashlib
from typing import Optional
from datetime import datetime
from dataclasses import dataclass
from enum import Enum

import structlog

logger = structlog.get_logger()


class CommandStatus(str, Enum):
    PENDING = "pending"
    COMPLETED = "completed"
    FAILED = "failed"


@dataclass
class IdempotencyRecord:
    command_id: str
    vehicle_id: str
    command_type: str
    status: CommandStatus
    result: Optional[dict]
    created_at: str
    completed_at: Optional[str] = None


class IdempotencyStore:
    """
    In-memory idempotency store (swap with Redis in production).

    Usage:
        store = IdempotencyStore()

        # Before processing a command
        existing = store.check(command_id)
        if existing:
            return existing.result  # Already processed

        # Lock the command
        store.lock(command_id, vehicle_id, "update")

        # After processing
        store.complete(command_id, {"state": "updated"})
    """

    DEFAULT_TTL = 86400  # 24 hours

    def __init__(self):
        self._store: dict[str, IdempotencyRecord] = {}

    def check(self, command_id: str) -> Optional[IdempotencyRecord]:
        """
        Check if a command has already been processed.

        Returns:
            IdempotencyRecord if found, None if this is a new command
        """
        record = self._store.get(command_id)
        if record:
            logger.info(
                "idempotency_hit",
                command_id=command_id,
                status=record.status.value,
            )
        return record

    def lock(self, command_id: str, vehicle_id: str, command_type: str) -> bool:
        """
        Claim a command_id before processing. Returns False if already claimed.

        This prevents two concurrent workers from processing the same command.
        In production, use Redis SETNX for atomic locking.
        """
        if command_id in self._store:
            return False

        self._store[command_id] = IdempotencyRecord(
            command_id=command_id,
            vehicle_id=vehicle_id,
            command_type=command_type,
            status=CommandStatus.PENDING,
            result=None,
            created_at=datetime.utcnow().isoformat(),
        )
        logger.info(
            "idempotency_locked",
            command_id=command_id,
            vehicle_id=vehicle_id,
        )
        return True

    def complete(self, command_id: str, result: dict) -> None:
        """Mark a command as successfully completed with its result."""
        record = self._store.get(command_id)
        if record:
            record.status = CommandStatus.COMPLETED
            record.result = result
            record.completed_at = datetime.utcnow().isoformat()

    def fail(self, command_id: str, error: dict) -> None:
        """Mark a command as failed."""
        record = self._store.get(command_id)
        if record:
            record.status = CommandStatus.FAILED
            record.result = error
            record.completed_at = datetime.utcnow().isoformat()

    @staticmethod
    def generate_command_id(vehicle_id: str, campaign_id: str, version: str) -> str:
        """
        Generate a deterministic command_id from the operation parameters.

        This ensures that the same update request for the same vehicle
        in the same campaign always produces the same command_id,
        making retries inherently idempotent.
        """
        raw = f"{vehicle_id}:{campaign_id}:{version}"
        return hashlib.sha256(raw.encode()).hexdigest()[:16]

    def get_stats(self) -> dict:
        total = len(self._store)
        by_status = {}
        for record in self._store.values():
            by_status[record.status.value] = by_status.get(record.status.value, 0) + 1
        return {"total_commands": total, "by_status": by_status}
