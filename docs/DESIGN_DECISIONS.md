# Design Decisions

This document captures the rationale behind key architectural choices in the
OTA Fleet Deployment Orchestrator. These are the kinds of trade-offs that
come up in real-world distributed systems for connected vehicles.

---

## 1. Pull-Based vs Push-Based Update Model

**Decision:** Pull-based (vehicle polls for updates when conditions are safe).

**Rationale:**
The automotive context makes push-based delivery unreliable and potentially
dangerous. Vehicles may be driving, have poor connectivity, or be in areas
with metered data. A pull-based model lets the vehicle decide *when* to
check for and apply updates based on local conditions:

- Is the vehicle parked?
- Is it connected to Wi-Fi (vs cellular)?
- Is battery level sufficient?
- Is it within a maintenance window?

The deployment engine *enqueues* updates and *offers* them when the vehicle
polls. The vehicle *accepts* based on local safety checks. This separation
of concerns is critical for automotive safety compliance (ISO 24089).

**Trade-off:** Pull-based means updates propagate slower than push. For
critical security patches, we support a "priority" flag that increases
poll frequency on the vehicle side.

---

## 2. Circuit Breaker Threshold Calibration

**Decision:** Default threshold of 15% failure rate over a sliding window of 50 results, with a minimum of 10 samples.

**Rationale:**
Too sensitive (e.g., 5%) causes false positives — a single vehicle with
hardware issues trips the breaker for the entire fleet. Too lenient (e.g.,
30%) lets a bad firmware version propagate too far before halting.

15% was chosen because:
- It tolerates isolated device-specific failures (bad flash memory, etc.)
- It catches firmware-level bugs that affect a class of vehicles
- With a window of 50, it requires 8+ failures to trip — not a fluke

The half-open recovery state (5 test vehicles) allows gradual verification
after a fix is deployed, without risking the full fleet.

**Production enhancement:** In a real system, the threshold would be
configurable per campaign and could use a more sophisticated anomaly
detection model that considers failure *types*, not just rates.

---

## 3. At-Least-Once vs Exactly-Once Command Delivery

**Decision:** At-least-once delivery with idempotency layer.

**Rationale:**
Exactly-once delivery in a distributed system with unreliable network
(cellular, satellite) is effectively impossible without prohibitive
overhead. Instead, we accept that commands may be delivered multiple
times and make processing idempotent:

1. Every command carries a deterministic `command_id` derived from
   `hash(vehicle_id + campaign_id + version)`.
2. The idempotency store checks: has this command been processed?
3. If yes → return cached result. If no → process and store result.

This means a vehicle that reconnects and replays pending commands
is handled gracefully. The server simply returns the cached outcome
for already-processed commands.

**Trade-off:** The idempotency store adds latency (one Redis lookup per
command) and storage overhead. TTL-based expiry (24 hours) keeps the
store from growing unbounded.

---

## 4. State Machine with Explicit Transitions

**Decision:** Enumerate all valid state transitions in a whitelist. Any
transition not in the whitelist is rejected with an error.

**Rationale:**
In a fleet of millions of vehicles, race conditions are inevitable.
Two common scenarios:

- The campaign orchestrator sends "start download" while the vehicle
  is simultaneously going offline → two conflicting state transitions
  arrive at the server.
- A retry timer fires for a vehicle that has already recovered and
  completed its update → the retry would incorrectly reset progress.

By defining an explicit transition table, we make illegal states
*unrepresentable*. The state machine rejects invalid transitions at the
boundary rather than allowing corrupt state to propagate.

**The offline recovery map** is a critical detail: when a vehicle comes
back online, we need to know *where* to resume. Naive approaches restart
from the beginning, wasting bandwidth and time. Our approach records
the pre-offline state and resumes at the correct point, preserving
partial download progress.

---

## 5. Deployment Strategy as a First-Class Abstraction

**Decision:** Strategy pattern with Canary, Rolling, and Blue-Green
as pluggable implementations.

**Rationale:**
Different firmware updates carry different risk profiles:

- **UI tweaks:** Low risk → Rolling with large batches for speed
- **ECU firmware:** High risk → Canary with manual phase gates
- **Security patches:** Urgent but risky → Blue-Green for instant rollback

Making the strategy a first-class concept (not hardcoded logic) means:
1. New strategies can be added without modifying the engine
2. Campaign operators choose the strategy per deployment
3. The audit trail records which strategy was used and why

**Production enhancement:** Add a "custom" strategy that accepts an
arbitrary phase definition (e.g., 5% → 15% → 40% → 100%) for teams
that need finer-grained control.

---

## 6. Immutable Audit Trail

**Decision:** Append-only audit log with no update or delete capability.

**Rationale:**
Automotive OTA is a regulated domain. UNECE R156 and ISO 24089 require
traceability of all software updates applied to vehicles. The audit log
must answer:

- What version was installed on vehicle X at time T?
- Who authorized the campaign?
- Why was a campaign halted?
- What was the failure rate when the circuit breaker tripped?

Making the log immutable (append-only) ensures that audit records cannot
be tampered with after the fact. In production, this would be backed by
an append-only datastore (e.g., Amazon QLDB or a write-once S3 bucket).

---

## 7. Separation of Download, Verify, and Install Phases

**Decision:** Split the update process into discrete DOWNLOADING →
VERIFYING → INSTALLING phases rather than a single "updating" state.

**Rationale:**
Each phase has different failure modes and recovery strategies:

- **Download failure:** Resume from byte offset (HTTP Range requests)
- **Verification failure:** Re-download (the package is corrupt)
- **Install failure:** Rollback to previous version (the package is
  valid but incompatible)

Lumping these into one state makes it impossible to distinguish between
"the download was interrupted" (resume) and "the install bricked the
ECU" (rollback). The granular state machine enables precise recovery
actions for each failure mode.
