"""
REST API endpoints for OTA Fleet Deployment.

All endpoints follow REST conventions with proper status codes,
validation, and error handling.
"""

from fastapi import APIRouter, HTTPException, Query
from typing import Optional

from app.models.schemas import (
    CreateCampaignRequest,
    VehicleCommandRequest,
    CampaignResponse,
    VehicleResponse,
)
from app.services.deployment_engine import (
    DeploymentEngine,
    CampaignConfig,
    DeploymentStrategy,
)
from app.core.state_machine import VehicleState

router = APIRouter(prefix="/api/v1")

# Single engine instance (in production, use dependency injection)
engine = DeploymentEngine()


# --- Fleet Setup ---

@router.post("/fleet/initialize", tags=["Fleet"])
def initialize_fleet(count: int = Query(96, ge=1, le=10000)):
    """Initialize a simulated fleet of vehicles."""
    for i in range(count):
        vehicle_id = f"VIN-{str(i).zfill(5)}"
        vehicle = engine.register_vehicle(vehicle_id)
        # Simulate some vehicles being offline
        if i % 12 == 0:
            vehicle.current_state = VehicleState.OFFLINE
            vehicle._state_before_offline = VehicleState.IDLE

    total = len(engine.vehicles)
    offline = sum(
        1 for v in engine.vehicles.values()
        if v.current_state == VehicleState.OFFLINE
    )
    return {
        "fleet_size": total,
        "online": total - offline,
        "offline": offline,
    }


# --- Campaign Endpoints ---

@router.post("/campaigns", tags=["Campaigns"], status_code=201)
def create_campaign(req: CreateCampaignRequest):
    """Create a new deployment campaign."""
    config = CampaignConfig(
        target_version=req.target_version,
        source_version=req.source_version,
        strategy=req.strategy,
        batch_size=req.batch_size,
        failure_threshold=req.failure_threshold,
    )
    campaign = engine.create_campaign(config)
    return {
        "campaign_id": campaign.id,
        "status": campaign.status.value,
        "strategy": config.strategy.value,
        "target_version": config.target_version,
        "fleet_size": len(engine.vehicles),
    }


@router.post("/campaigns/{campaign_id}/start", tags=["Campaigns"])
def start_campaign(campaign_id: str):
    """Start executing a campaign."""
    try:
        campaign = engine.start_campaign(campaign_id)
        return engine.get_campaign_progress(campaign_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.post("/campaigns/{campaign_id}/pause", tags=["Campaigns"])
def pause_campaign(campaign_id: str):
    """Pause an active campaign."""
    campaign = engine.pause_campaign(campaign_id)
    return {"campaign_id": campaign_id, "status": campaign.status.value}


@router.post("/campaigns/{campaign_id}/abort", tags=["Campaigns"])
def abort_campaign(campaign_id: str):
    """Abort a campaign and roll back in-progress vehicles."""
    campaign = engine.abort_campaign(campaign_id)
    return engine.get_campaign_progress(campaign_id)


@router.get("/campaigns/{campaign_id}", tags=["Campaigns"])
def get_campaign(campaign_id: str):
    """Get campaign progress and status."""
    result = engine.get_campaign_progress(campaign_id)
    if "error" in result:
        raise HTTPException(status_code=404, detail=result["error"])
    return result


# --- Vehicle Endpoints ---

@router.get("/vehicles", tags=["Vehicles"])
def list_vehicles(
    state: Optional[str] = Query(None, description="Filter by state"),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    """List vehicles with optional state filter."""
    vehicles = list(engine.vehicles.values())
    if state:
        vehicles = [v for v in vehicles if v.current_state.value == state]

    total = len(vehicles)
    page = vehicles[offset : offset + limit]

    return {
        "total": total,
        "limit": limit,
        "offset": offset,
        "vehicles": [v.to_dict() for v in page],
    }


@router.get("/vehicles/{vehicle_id}", tags=["Vehicles"])
def get_vehicle(vehicle_id: str):
    """Get a specific vehicle's status and history."""
    vehicle = engine.vehicles.get(vehicle_id)
    if not vehicle:
        raise HTTPException(status_code=404, detail="Vehicle not found")

    return {
        **vehicle.to_dict(),
        "history": [
            {
                "from": t.from_state.value,
                "to": t.to_state.value,
                "reason": t.reason,
                "timestamp": t.timestamp.isoformat(),
                "command_id": t.command_id,
            }
            for t in vehicle.history
        ],
    }


@router.post("/vehicles/{vehicle_id}/command", tags=["Vehicles"])
def send_vehicle_command(vehicle_id: str, req: VehicleCommandRequest):
    """
    Send an idempotent update command to a vehicle.

    If the same command_id has been processed before, returns
    the cached result without re-executing.
    """
    if vehicle_id not in engine.vehicles:
        raise HTTPException(status_code=404, detail="Vehicle not found")

    result = engine.process_vehicle_update(vehicle_id, req.campaign_id)
    return result


@router.post("/vehicles/{vehicle_id}/reconnect", tags=["Vehicles"])
def handle_reconnect(vehicle_id: str):
    """
    Handle vehicle reconnection after being offline.

    Automatically resumes the update at the correct state.
    """
    result = engine.handle_vehicle_reconnect(vehicle_id)
    if result is None:
        raise HTTPException(
            status_code=400,
            detail="Vehicle is not offline or not found",
        )
    return result


# --- Monitoring ---

@router.get("/metrics", tags=["Monitoring"])
def get_metrics():
    """Get real-time fleet deployment metrics."""
    state_counts: dict[str, int] = {}
    for v in engine.vehicles.values():
        s = v.current_state.value
        state_counts[s] = state_counts.get(s, 0) + 1

    return {
        "fleet_size": len(engine.vehicles),
        "by_state": state_counts,
        "circuit_breaker": engine.circuit_breaker.get_status(),
        "idempotency": engine.idempotency_store.get_stats(),
        "active_campaigns": len(engine.campaigns),
    }


@router.get("/audit-log", tags=["Monitoring"])
def get_audit_log(
    limit: int = Query(50, ge=1, le=500),
    event: Optional[str] = Query(None),
):
    """Query the immutable audit trail."""
    logs = engine.audit_log
    if event:
        logs = [l for l in logs if l.get("event") == event]
    return {"total": len(logs), "entries": logs[-limit:]}


@router.get("/circuit-breaker", tags=["Monitoring"])
def get_circuit_breaker():
    """Get circuit breaker status."""
    return engine.circuit_breaker.get_status()


@router.post("/circuit-breaker/reset", tags=["Monitoring"])
def reset_circuit_breaker():
    """Manually reset the circuit breaker (operator override)."""
    engine.circuit_breaker.force_close()
    return {"status": "closed", "message": "Circuit breaker manually reset"}
