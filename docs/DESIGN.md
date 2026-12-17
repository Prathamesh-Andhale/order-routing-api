# Order Routing API — Architecture & Design Document

**Project:** Order Routing API (Technical Assignment)  
**Author:** Prathamesh Andhale  
**Stack:** Python 3, FastAPI, Pydantic v2, SQLite (WAL), Pytest  

---

## 1. Problem Statement & Design Goals

A regional logistics operator manages drivers and trucks across four Indian depots (`DEL`, `BOM`, `BLR`, `HYD`). Incoming orders arrive individually or in batches and must be matched to the best valid `(driver, truck)` pair—or rejected with an actionable, rule-level diagnostic explanation.

### Key Engineering Goals
1. **Strict correctness on all 8 hard rules:** Never violate vehicle capacity, cold-chain, hazmat, heavy licence (`GVW > 7,500 kg`), depot locality, pickup radius (`<= 100 km`), availability, or the 9-hour daily shift limit.
2. **Capacity-preserving dispatch:** Score valid pairs to avoid wasting scarce specialized vehicles (`reefer`, `reefer_hv`), hazmat-certified drivers, HMV licences, or oversized `20ft` trucks on small parcels.
3. **Explainability by default:** Every assignment includes a score breakdown and human-readable justification; every unroutable order returns the exact blocking rule IDs and per-depot diagnostics rather than a generic error.
4. **Production-grade real-world semantics:** Idempotent retries, transactional concurrency protection, smart batch ordering, untrusted CSV sanitization, strict schema validation, and restart persistence.

---

## 2. High-Level Architecture

```mermaid
flowchart LR
    Client["API Caller (Single / Batch / Lifecycle)"] --> FastAPI["FastAPI Layer (app/main.py)\nPydantic Validation (422)"]
    FastAPI --> Repo["RoutingRepository (app/repository.py)\nRLock + SQLite BEGIN IMMEDIATE"]
    Repo --> Engine["Pure Routing Engine (app/routing.py)\n8 Hard Rules + Scoring + Diagnostics"]
    Engine --> Geo["Haversine Geo (app/geo.py)\nR = 6,371 km"]
    Repo --> DB[("SQLite WAL (data/routing.db)\ndrivers / trucks / assignments")]
    CSV["Initial CSVs (data/*.csv)"] --> Loader["Untrusted Data Auditor (app/data_loader.py)\nSanitization & Quarantine"]
    Loader --> Repo
```

### Module Responsibilities
| Module | Responsibility |
|---|---|
| `app/config.py` | Central domain constants (depot coordinates, speed `40 km/h`, handling `0.5h`, max hours `9.0h`, radius `100 km`, GVW threshold `7,500 kg`) and environment configuration (`ROUTING_DATA_DIR`, `ROUTING_DB_PATH`). |
| `app/geo.py` | Great-circle Haversine distance (`R = 6,371 km`) with numerical clamping to `[0, 1]`. |
| `app/models.py` | Strict Pydantic v2 schemas (`OrderRequest`, `AssignmentRecord`, `UnroutableResponse`, `BatchRouteResponse`, `DataAuditSummary`) enforcing finite floats, coordinate ranges, positive weight/volume, and strict booleans/enums. |
| `app/data_loader.py` | Defensive CSV parser that strips whitespace, normalizes values, detects duplicate IDs and malformed quantities, and produces a structured `DataAuditSummary`. |
| `app/routing.py` | Stateless routing core: hard-rule evaluator, multi-factor scoring function, batch prioritization heuristic, and per-depot failure diagnostics. |
| `app/repository.py` | Persistence & concurrency layer using SQLite (`WAL` mode) with `threading.RLock`, `BEGIN IMMEDIATE` transactions, partial unique indexes, and idempotency checks. |
| `app/main.py` | FastAPI lifespan management, HTTP endpoints, query validation, and clean error mapping (`404`, `409`, `422`). |

---

## 3. Data Audit Findings ("Data You Do Not Trust")

Before trusting the input CSVs (`data/drivers.csv`, `data/trucks.csv`, `data/orders.csv`), `app/data_loader.py` validates every row and surfaces findings via `GET /fleet/audit` and `GET /health`:

| File | Finding | Count / IDs | Handling Decision |
|---|---|---|---|
| `orders.csv` | Zero weight & volume (`weight_kg=0, volume_m3=0.0`) | Row 29 (`O0028`) | **Rejected** at ingestion; cannot dispatch zero-mass cargo. |
| `orders.csv` | Duplicate `order_id` with conflicting payload | Row 31 (`O0001`) | **First row kept**, duplicate rejected and recorded in audit log. |
| `trucks.csv` | Vehicles currently in maintenance | `T004`, `T011` | Loaded as valid fleet records, flagged as **warning**, blocked by Rule 1. |
| `drivers.csv` | Drivers off duty (`on_duty=false`) | `D001`, `D002` | Loaded, flagged as **warning**, blocked by Rule 1. |
| `drivers.csv` | Drivers with `8.5h` already driven today | `D007, D008, D012, D017, D023, D029` | Loaded, flagged as **warning** (with `0.5h` handling time alone, any >0 km trip exceeds `9.0h` under Rule 7). |
| `drivers.csv` | Duplicate human names across distinct IDs | e.g., `Pradeep Kumar` (`D001`, `D012`) | All lookups and constraints strictly key on `driver_id`, never `name`. |

**Important Distinction (`orders.csv` Valid-Schema vs Unroutable):**  
Orders like `O0020` (`6100 kg`, `39.7 m3` > max truck `38.0 m3`), `O0026` (`9000 kg` > max truck `7000 kg`), `O0027` (`BOM` temp-controlled + hazmat where `BOM` has `T016` `reefer_hv` but **zero** `hazmat_certified` drivers), and `O0029` (`HYD` to `DEL` ~1,254 km = `31.88h`) have valid schemas and are handled gracefully by the router as `unroutable` with exact rule explanations.

---

## 4. Database Schema & State Lifecycle

State is stored in SQLite (`data/routing.db`) across three tables:

```sql
drivers (driver_id PK, name, licence_class, hazmat_certified, depot, hours_driven_today, on_duty, rating)
trucks  (truck_id PK, type, capacity_kg, capacity_m3, gvw_kg, refrigerated, hazmat_approved, depot, status)
assignments (
    order_id PK, order_payload_json, customer, priority, status,
    depot, driver_id FK, truck_id FK,
    driver_snapshot_json, truck_snapshot_json,
    depot_to_pickup_km, pickup_to_drop_km, total_km, estimated_hours,
    score, score_breakdown_json, reason, created_at, completed_at, cancelled_at
)
```

### Database-Enforced Mutual Exclusion
Even beyond application locking, two partial unique indexes make double-booking impossible at the storage layer:
```sql
CREATE UNIQUE INDEX idx_open_driver ON assignments(driver_id) WHERE status = 'assigned';
CREATE UNIQUE INDEX idx_open_truck  ON assignments(truck_id)  WHERE status = 'assigned';
```

### Assignment State Machine
```mermaid
stateDiagram-v2
    [*] --> assigned: "POST /orders/route (valid pair found)"
    assigned --> assigned: "Retry POST /orders/route (same payload -> idempotent replay)"
    assigned --> completed: "POST /assignments/{id}/complete (+hours, frees driver & truck)"
    assigned --> cancelled: "DELETE /assignments/{id} (frees driver & truck)"
    cancelled --> assigned: "POST /orders/route (re-dispatched)"
    completed --> completed: "Retry /complete (idempotent, +0h)"
```

---

## 5. Routing Rules & Diagnostic Engine

### Hard Rules (1–8)
For each depot within `100 km` of `pickup`, every `(driver, truck)` pair at that depot is evaluated against:
1. `RULE_1 (availability)`: `truck.status == "available"`, `driver.on_duty == True`, neither assigned to an open order.
2. `RULE_2 (truck_capacity)`: `capacity_kg >= weight_kg` and `capacity_m3 >= volume_m3`.
3. `RULE_3 (temperature_control)`: `temp_controlled` requires `truck.refrigerated`.
4. `RULE_4 (hazmat_certification)`: `hazmat` requires `truck.hazmat_approved` and `driver.hazmat_certified`.
5. `RULE_5 (hmv_licence)`: `gvw_kg > 7500` requires `driver.licence_class == "HMV"`.
6. `RULE_6 (same_depot)`: `driver.depot == truck.depot`.
7. `RULE_7 (daily_driving_hours)`: `hours_driven_today + ((d_depot_pickup + d_pickup_drop) / 40.0 + 0.5) <= 9.0`.
8. `RULE_8 (pickup_within_100km)`: `d_depot_pickup <= 100.0`.

### Why Failure Diagnostics Check Reachable Depots First
A naive diagnostic that checks all pairs globally would blame `RULE_8` (`>100 km`) for `BOM/BLR/HYD` on a Delhi order that actually failed due to overweight cargo at Delhi! Instead, `diagnose_unroutable`:
1. Filters depots within `100 km` of pickup. If none are within `100 km`, `RULE_8` is reported with the nearest depot distance.
2. Inside reachable depot(s), evaluates truck eligibility and driver eligibility separately:
   - If 0 trucks qualify -> reports truck rules (`RULE_1`, `RULE_2`, `RULE_3`, `RULE_4`).
   - If 0 drivers qualify -> reports driver rules (`RULE_1`, `RULE_4`, `RULE_7`). (For example, `O0027` in `BOM` accurately reports `RULE_4`: `T016` qualifies as a truck, but 0/8 `BOM` drivers are `hazmat_certified`.)
   - If both pools are non-empty yet 0 pairs form -> isolates cross-entity `RULE_5` (`hmv_licence`), as seen when only `reefer_hv` and `LMV` drivers remain at `DEL`.

---

## 6. Scoring Model & Empirical Tuning

When multiple valid pairs exist, `score_candidate` computes:

$$\text{Score} = S_{\text{capacity}} + S_{\text{quality}} + S_{\text{headroom}} + S_{\text{proximity}} - P_{\text{preservation}}$$

| Component | Weight / Formula | Purpose |
|---|---|---|
| `capacity_fit_score` | `40 * (0.5 * fit_ratio + 0.5 * (1 - excess_ratio))` | Rewards high utilization **and** penalizes absolute spare kg/m³ so small parcels (`66 kg`) strongly prefer `mini`/`14ft` over `20ft`. |
| `driver_quality_score` | `25 * rating_norm` (`express`) / `8 * rating_norm` (`standard`) | Gives express orders the highest-rated eligible driver. |
| `shift_headroom_score` | `10 * headroom_norm` (`express`) / `12 * headroom_norm` (`standard`) | Balances daily workload across standard dispatches to minimize fatigue. |
| `depot_proximity_score` | `10 * (1 - depot_to_pickup_km / 100)` | Minimizes deadhead distance when multiple depots are reachable. |
| `capability_preservation_penalty` | `+25` unused reefer, `+20` unused hazmat driver, `+12` unused hazmat truck, `+5` HMV on `<=7500 kg` truck | Preserves scarce certifications and specialized trucks for orders that require them. |

### Key Design Iteration Caught During Testing
In early testing on `BLR` order `O0021` (`66 kg`, `hazmat=True`), all `hazmat_certified` drivers at `BLR` also held `HMV` licences. With an overly large `-15` HMV preservation penalty and utilization-only capacity scoring (`66/4000 = 1.6%` vs `66/7000 = 0.9%`), the router initially preferred `20ft` (`T022`) over `14ft` (`T021`) to avoid the HMV penalty—wasting the depot's sole `20ft` truck! Incorporating absolute `excess_ratio` into `capacity_fit_score` and tuning the HMV penalty to `-5` immediately fixed this so `14ft` (`T021`) wins cleanly for small hazmat parcels while still preferring `LMV` drivers whenever an `LMV` driver is eligible.

---

## 7. Real-World Behaviour (Part C)

1. **Repeated Calls (Idempotency):** Each order stores a canonical JSON payload fingerprint. Replaying `POST /orders/route` with identical `order_id` and attributes returns the existing assignment (`idempotent_replay: true`) without double-booking. Mutating fields for an existing `order_id` returns `409 Conflict`. `POST /complete` and `DELETE` are similarly idempotent.
2. **Concurrent Requests:** `RoutingRepository` wraps every state transition in `threading.RLock` + SQLite `BEGIN IMMEDIATE`, backed by partial unique indexes on active driver/truck assignments. Under a 6-way concurrent burst targeting `BLR`'s single `20ft` truck, exactly 1 request acquires the truck and 5 cleanly receive `unroutable`.
3. **Batch Dispatch Ordering:** `POST /orders/route-batch` executes atomically inside one transaction, sorting orders by `(priority == express, specialized_flags_count, max(weight/7000, volume/38))` so urgent and equipment-constrained orders do not lose scarce trucks to small standard parcels.
4. **Validation vs Business Rejection:** Bad input (`weight <= 0`, `NaN`, out-of-bounds coordinates, unknown priority) returns `422 Unprocessable Content`. Valid orders with no available fleet match return `200 OK` with `routed: false` and structured blocking diagnostics.
5. **Restart Durability:** SQLite persistence ensures assignments, completed driver hours, and cancellations survive process restarts.

---

## 8. Testing & Verification

The automated suite (`pytest`) includes **21 unit and integration tests** across three modules:
- `tests/test_rules.py`: Boundary and violation tests for all 8 hard rules, Haversine distance accuracy, scoring preferences, and diagnostics.
- `tests/test_data_loader.py`: Real CSV audit verification (`O0028`, duplicate `O0001`, `T004`/`T011`, `D001`/`D002`) plus synthetic dirty CSV quarantine tests.
- `tests/test_api.py`: Full HTTP endpoint coverage, retry idempotency, `409` conflicts, `422` validation errors, `ThreadPoolExecutor` concurrency contention, batch prioritization, cancel/complete lifecycle, and simulated process restart persistence.

Running `scripts/demo_batch.py` against the 28 valid orders in `data/orders.csv` routes **16 orders** and identifies **12 unroutable orders** with exact blocking rules (`RULE_2`, `RULE_4`, `RULE_5`, `RULE_7`, `RULE_1`).

---

## 9. Future Enhancements

- **Global Batch Optimization:** Solve batch assignment via Min-Cost Max-Flow or MILP (OR-Tools) to maximize total assigned orders globally.
- **Road-Network Routing:** Replace straight-line Haversine distance with OSRM/Mapbox matrix calls and traffic-aware travel speeds.
- **Continuous Chained Dispatching:** Track vehicle drop-off coordinates to chain nearby next pickups without assuming a depot return.
- **PostgreSQL Migration:** Replace SQLite with PostgreSQL + Alembic + `FOR UPDATE SKIP LOCKED` for horizontal multi-replica API scaling.
