# OTA Fleet Deployment Orchestrator

A production-grade OTA (Over-The-Air) software update orchestration engine designed for connected vehicle fleets. Built to demonstrate distributed systems patterns for managing firmware deployments across millions of vehicles operating in unreliable network conditions.

## Why This Exists

Connected vehicles present unique deployment challenges that don't exist in traditional cloud infrastructure:

- **Vehicles go offline unpredictably** — updates must resume, not restart
- **Network connectivity is unreliable** — partial downloads are the norm, not the exception
- **Updates must happen in safe conditions** — you can't update brakes while driving
- **Race conditions at scale** — concurrent state transitions across millions of endpoints
- **Rollback must be instant** — a bad firmware update can brick a vehicle

This project implements a deployment orchestration engine that handles all of these constraints.

## Architecture

```
┌─────────────────────────────────────────────────────────┐
│                    API Gateway (FastAPI)                │
│         /campaigns  /vehicles  /deployments             │
├─────────────────────────────────────────────────────────┤
│                                                         │
│  ┌──────────────┐  ┌──────────────┐  ┌──────────────┐   │
│  │  Campaign    │  │  Deployment  │  │  Vehicle     │   │
│  │  Manager     │  │  Engine      │  │  Registry    │   │
│  └──────┬───────┘  └──────┬───────┘  └──────┬───────┘   │
│         │                 │                  │          │
│  ┌──────▼─────────────────▼──────────────────▼───────┐  │
│  │              State Machine Engine                 │  │
│  │  IDLE → QUEUED → DOWNLOADING → INSTALLING → DONE  │  │
│  │              ↕ OFFLINE  ↕ FAILED  ↕ RETRYING      │  │
│  └──────────────────────┬────────────────────────────┘  │
│                         │                               │
│  ┌──────────────────────▼────────────────────────────┐  │
│  │                Circuit Breaker                    │  │
│  │  Monitors failure rate → auto-halts campaign      │  │
│  └──────────────────────┬────────────────────────────┘  │
│                         │                               │
│  ┌──────────────┐  ┌────▼─────────┐  ┌──────────────┐   │
│  │  Idempotency │  │  Command     │  │  Audit Log   │   │
│  │  Store       │  │  Queue       │  │ (append-only)│   │
│  │  (Redis)     │  │  (Redis)     │  │              │   │
│  └──────────────┘  └──────────────┘  └──────────────┘   │
└─────────────────────────────────────────────────────────┘
```

## Key Design Patterns

### 1. Vehicle State Machine
Every vehicle update follows a deterministic state machine with explicit transitions.
No state can be skipped. Offline recovery re-enters at the exact interrupted state.

### 2. Idempotent Commands
Every update command carries a unique `command_id`. The idempotency store
(Redis) ensures duplicate commands are safely ignored — critical when
vehicles reconnect and replay pending commands.

### 3. Circuit Breaker
If the failure rate exceeds a configurable threshold during a campaign,
the circuit breaker trips and halts all pending deployments. This prevents
a bad firmware version from propagating across the entire fleet.

### 4. Deployment Strategies
- **Canary**: 10% → 50% → 100% with health checks between phases
- **Rolling**: Fixed batch size with configurable parallelism
- **Blue-Green**: 50/50 split with instant rollback capability

### 5. Audit Trail
Every state transition is logged immutably with timestamp, actor,
previous state, new state, and metadata. Required for automotive
compliance (ISO 24089, UNECE R156).

## Quick Start

```bash
# Clone and setup
git clone https://github.com/YOUR_USERNAME/ota-deployment-orchestrator.git
cd ota-deployment-orchestrator

# Install dependencies
pip install -r requirements.txt

# Start Redis (required for queue and idempotency store)
docker run -d -p 6379:6379 redis:7-alpine

# Run the server
uvicorn app.main:app --reload --port 8000

# Open API docs
open http://localhost:8000/docs
```

## API Endpoints

| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/api/v1/campaigns` | Create a new deployment campaign |
| GET | `/api/v1/campaigns/{id}` | Get campaign status and progress |
| POST | `/api/v1/campaigns/{id}/start` | Start campaign execution |
| POST | `/api/v1/campaigns/{id}/pause` | Pause an active campaign |
| POST | `/api/v1/campaigns/{id}/abort` | Abort campaign with rollback |
| GET | `/api/v1/vehicles` | List all vehicles with current state |
| GET | `/api/v1/vehicles/{id}/history` | Get update history for a vehicle |
| POST | `/api/v1/vehicles/{id}/command` | Send idempotent update command |
| GET | `/api/v1/metrics` | Real-time deployment metrics |
| GET | `/api/v1/audit-log` | Query immutable audit trail |

## Running Tests

```bash
pytest tests/ -v --cov=app
```

## Tech Stack

- **API**: Python 3.11+ / FastAPI
- **Queue**: Redis (command queue + idempotency store)
- **State Management**: Finite state machine with transition validation
- **Monitoring**: Prometheus metrics + structured JSON logging
- **Testing**: pytest with async test support

## Design Decisions

See [docs/DESIGN_DECISIONS.md](docs/DESIGN_DECISIONS.md) for detailed rationale on:
- Why a pull-based model over push for vehicle updates
- How the circuit breaker threshold is calibrated
- Trade-offs between at-least-once vs exactly-once delivery
- State machine recovery after extended offline periods

## License

MIT
