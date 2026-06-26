"""API request/response models."""

from typing import Optional
from pydantic import BaseModel, Field

from app.core.state_machine import VehicleState
from app.services.deployment_engine import DeploymentStrategy


class CreateCampaignRequest(BaseModel):
    target_version: str = Field(..., example="2.5.0")
    source_version: str = Field(..., example="2.4.1")
    strategy: DeploymentStrategy = DeploymentStrategy.CANARY
    batch_size: int = Field(5, ge=1, le=100)
    failure_threshold: float = Field(0.15, ge=0.01, le=1.0)


class VehicleCommandRequest(BaseModel):
    command_id: Optional[str] = None  # Auto-generated if not provided
    action: str = Field(..., example="update")
    campaign_id: str


class CampaignResponse(BaseModel):
    campaign_id: str
    status: str
    strategy: str
    target_version: str
    progress_pct: float
    vehicles_total: int
    vehicles_updated: int
    vehicles_failed: int


class VehicleResponse(BaseModel):
    vehicle_id: str
    current_state: str
    retry_count: int
    download_progress: float
    install_progress: float


class FleetStatusResponse(BaseModel):
    total_vehicles: int
    by_state: dict[str, int]
    circuit_breaker: dict


class AuditLogEntry(BaseModel):
    timestamp: str
    event: str
    data: dict = {}
