# Order Routing API

A FastAPI + SQLite logistics dispatch service that assigns each incoming delivery order to the optimal valid **(driver, truck)** pair across four regional depots (`DEL`, `BOM`, `BLR`, `HYD`), or returns an accurate rule-by-rule explanation when no valid assignment exists.

> **Architecture & Design Document:** See [`docs/DESIGN.md`](docs/DESIGN.md) for the full system design, data audit findings, scoring analysis, and production trade-offs.

---

## Tech Stack

- **Python 3.11+** (tested on Python 3.14)
- **FastAPI + Pydantic v2** for REST API routing, OpenAPI documentation, and strict input validation
- **SQLite (WAL mode)** for restart-persistent fleet state and transactional concurrency safety
- **Pytest + HTTPX** for unit and integration testing

---

## Setup & Running Locally

All commands below assume you are inside the `order_routing_api/` directory.

```bash
# 1. Create and activate a virtual environment
python3 -m venv .venv
source .venv/bin/activate

# 2. Install dependencies
pip install -r requirements.txt

# 3. Start the API server
uvicorn app.main:app --reload --port 8000
```

Interactive OpenAPI docs are available at `http://127.0.0.1:8000/docs`.

### Running Tests (One Command)

```bash
pytest
```

### Demo Batch Run on Sample CSVs

```bash
python scripts/demo_batch.py
```

### Resetting State

Fleet state is persisted in `data/routing.db` (configured via optional `ROUTING_DB_PATH` and `ROUTING_DATA_DIR` environment variables). To reset the fleet back to the initial CSV snapshot, stop the server and delete `data/routing.db*`:

```bash
rm -f data/routing.db data/routing.db-wal data/routing.db-shm
```

---

## API Endpoints & Example Requests

| Method & Path | Purpose |
|---|---|
| `GET /health` | Service health check, fleet availability counts, and CSV audit summary |
| `GET /fleet/audit` | Detailed list of rejected rows and warnings found in startup CSVs |
| `GET /drivers` | List all drivers (`?available_only=true`, `?depot=DEL`) |
| `GET /trucks` | List all trucks (`?available_only=true`, `?depot=BOM`) |
| `POST /orders/route` | Route a single order (with idempotent retry support) |
| `POST /orders/route-batch` | Route a batch of orders atomically in priority/scarcity order |
| `GET /assignments` | List assignments (`?status=assigned\|completed\|cancelled`) |
| `GET /assignments/{order_id}` | Fetch one assignment by `order_id` |
| `DELETE /assignments/{order_id}` | Cancel an assignment and free both driver and truck |
| `POST /assignments/{order_id}/complete` | Mark an order delivered, free truck/driver, and credit trip hours |

### Example `curl` Calls

**1. Health Check**
```bash
curl -s http://127.0.0.1:8000/health | python3 -m json.tool
```

**2. List Available Drivers & Trucks (Filtered)**
```bash
curl -s "http://127.0.0.1:8000/drivers?available_only=true&depot=BOM"
curl -s "http://127.0.0.1:8000/trucks?available_only=true&depot=BOM"
```

**3. Route a Single Order (`POST /orders/route`)**
```bash
curl -s -X POST http://127.0.0.1:8000/orders/route \
  -H "Content-Type: application/json" \
  -d '{
    "order_id": "O0101",
    "customer": "Customer 13",
    "pickup_lat": 19.0625,
    "pickup_lon": 72.8046,
    "drop_lat": 19.8629,
    "drop_lon": 73.0565,
    "weight_kg": 2704,
    "volume_m3": 17.0,
    "temp_controlled": true,
    "hazmat": false,
    "priority": "standard"
  }'
```

Sample successful response (`200 OK`):
```json
{
  "order_id": "O0101",
  "customer": "Customer 13",
  "priority": "standard",
  "status": "assigned",
  "routed": true,
  "idempotent_replay": false,
  "depot": "BOM",
  "driver": {
    "driver_id": "D026",
    "name": "Pradeep Khan",
    "licence_class": "LMV",
    "hazmat_certified": false,
    "depot": "BOM",
    "hours_driven_today": 0.0,
    "remaining_hours": 9.0,
    "on_duty": true,
    "rating": 3.8,
    "assigned_order_id": "O0101",
    "available": false
  },
  "truck": {
    "truck_id": "T015",
    "type": "reefer",
    "capacity_kg": 3000.0,
    "capacity_m3": 18.0,
    "gvw_kg": 7400.0,
    "refrigerated": true,
    "hazmat_approved": false,
    "depot": "BOM",
    "status": "available",
    "assigned_order_id": "O0101",
    "available": false
  },
  "distance_km": {
    "depot_to_pickup_km": 7.84,
    "pickup_to_drop_km": 92.85,
    "total_km": 100.69
  },
  "estimated_hours": 3.02,
  "score": 60.707,
  "reason": "Depot BOM (7.8 km from pickup): truck T015 (reefer, 90% weight / 94% volume fit) + driver D026 (Pradeep Khan, LMV, balanced shift load (0.0h driven before trip, 3.02h est., rating 3.8/5.0)); non-hazmat driver preserves hazmat certification; LMV driver preserves HMV drivers for heavy trucks [score=60.71]."
}
```

Sample unroutable response (`200 OK`, never `500`):
```json
{
  "order_id": "O0027",
  "customer": "Customer 07",
  "priority": "express",
  "status": "unroutable",
  "routed": false,
  "reason": "Cannot route order O0027 from reachable depot BOM (0.7 km away): 0/8 drivers at BOM qualify for 0.88h trip (RULE_1 (availability): 1, RULE_4 (hazmat_certification): 8).",
  "blocking_rules": [
    {
      "rule_id": "RULE_4",
      "rule_name": "hazmat_certification",
      "description": "Hazmat orders require both a hazmat_approved truck and a hazmat_certified driver.",
      "affected_candidates": 8
    },
    {
      "rule_id": "RULE_1",
      "rule_name": "availability",
      "description": "Truck must be available and driver on_duty, with neither assigned to an open order.",
      "affected_candidates": 1
    }
  ]
}
```

**4. Route a Batch (`POST /orders/route-batch`)**
Accepts either `{"orders": [...]}` or a bare JSON array `[...]`:
```bash
curl -s -X POST http://127.0.0.1:8000/orders/route-batch \
  -H "Content-Type: application/json" \
  -d '{"orders": [ ... ]}'
```

**5. Inspect, Complete, or Cancel Assignments**
```bash
curl -s "http://127.0.0.1:8000/assignments?status=assigned"
curl -s http://127.0.0.1:8000/assignments/O0101
curl -s -X POST http://127.0.0.1:8000/assignments/O0101/complete
curl -s -X DELETE http://127.0.0.1:8000/assignments/O0101
```

---

## Hard Routing Rules

All 8 hard rules from `ASSIGNMENT.md` are enforced in [`app/routing.py`](app/routing.py) using great-circle Haversine distance (`R = 6,371 km` in [`app/geo.py`](app/geo.py)):

1. **Availability & Exclusivity:** Truck `status == "available"`, driver `on_duty == true`, and neither holds an open (`assigned`) order.
2. **Capacity:** `truck.capacity_kg >= order.weight_kg` and `truck.capacity_m3 >= order.volume_m3`.
3. **Temperature Control:** `temp_controlled == true` requires `truck.refrigerated == true`.
4. **Hazmat:** `hazmat == true` requires `truck.hazmat_approved == true` **and** `driver.hazmat_certified == true`.
5. **Heavy Vehicle Licence:** `truck.gvw_kg > 7,500` requires `driver.licence_class == "HMV"`.
6. **Same Depot:** Driver and truck must share the same home depot (`DEL`, `BOM`, `BLR`, `HYD`).
7. **9-Hour Daily Driving Limit:** `driver.hours_driven_today + ((depot_to_pickup + pickup_to_drop) / 40 + 0.5) <= 9.0`.
8. **100 km Pickup Radius:** `depot_to_pickup_km <= 100.0`.

---

## Scoring Rule (Choosing the Best Valid Pair)

When multiple `(driver, truck)` pairs pass all 8 hard rules, each pair receives a deterministic composite score (higher is better):

```text
score = capacity_fit_score (0..40)
      + driver_quality_score (0..25 express | 0..8 standard)
      + shift_headroom_score (0..10 express | 0..12 standard)
      + depot_proximity_score (0..10)
      - capability_preservation_penalty
```

1. **Truck Right-Sizing (`0..40` pts):** Combines utilization ratio (`0.7 * max(w_util, v_util) + 0.3 * min(w_util, v_util)`) and an inverse excess-capacity ratio (`1 - weighted_spare_capacity`). Including absolute spare capacity prevents small parcels (e.g., 66 kg) from treating `14ft` (4,000 kg) and `20ft` (7,000 kg) nearly identically in percentage terms.
2. **Priority-Aware Driver Selection (`0..25` + `0..10` vs `0..8` + `0..12`):**
   - `express` orders weight driver rating heavily (`25 pts`) so urgent shipments get top-rated drivers.
   - `standard` orders weight remaining shift headroom (`12 pts`) ahead of rating (`8 pts`) to balance daily workload and reduce fatigue risk.
3. **Depot Proximity (`0..10` pts):** Prefers closer depots (`1 - depot_to_pickup_km / 100`) to cut deadhead distance and fuel cost.
4. **Capability Preservation Penalties:**
   - `-25` for using a `refrigerated` truck on a non-temp-controlled order (only 2 reefers per depot).
   - `-20` for using a `hazmat_certified` driver on a non-hazmat order.
   - `-12` for using a `hazmat_approved` truck on a non-hazmat order.
   - `-5` for assigning an `HMV` driver to a light truck (`gvw_kg <= 7500`), keeping `HMV` drivers free for `20ft` and `reefer_hv` loads without forcing small orders onto oversized trucks.
5. **Deterministic Tie-Break:** `(-score, depot_to_pickup_km, truck.capacity_kg, -driver.rating, driver_id, truck_id)`.

---

## Real-World Behaviour & Engineering Decisions (Part C)

### 1. Repeated Calls (Idempotency)
- Retrying `POST /orders/route` with the exact same `order_id` and canonical order fields returns `200 OK` with the existing assignment (`"idempotent_replay": true`) without double-booking a driver or truck.
- Retrying the same `order_id` with **modified** attributes returns `409 Conflict`.
- `POST /assignments/{order_id}/complete` and `DELETE /assignments/{order_id}` are also idempotent: a repeated `/complete` returns `200 OK` with `"already_completed": true` and `hours_added: 0.0` so trip hours are never double-counted.

### 2. Two Requests at Once (Concurrency Safety)
- All mutating endpoints (`route`, `route-batch`, `cancel`, `complete`) acquire an in-process `threading.RLock` and open a SQLite `BEGIN IMMEDIATE` transaction.
- Partial unique indexes (`idx_open_driver` and `idx_open_truck` `WHERE status = 'assigned'`) enforce exclusivity at the database level as well. Verified with a 6-thread concurrent contention test on a single `20ft` truck.

### 3. Batch Ordering (`POST /orders/route-batch`)
- Rather than routing blindly in input order, `sort_batch_orders` processes:
  1. `express` orders before `standard` orders;
  2. constrained/specialized orders (`temp_controlled`, `hazmat`) before generic loads;
  3. heaviest/largest-volume orders before small parcels (since a 6,800 kg load only fits in `20ft`, while a 300 kg parcel fits in `mini`/`lcv`/`14ft`/`20ft`).
- Results are returned aligned to the caller's original index alongside `processing_rank` and `processing_order`.

### 4. Bad Input (`422 Unprocessable Content`)
- Strict Pydantic v2 validation rejects `weight_kg <= 0`, `volume_m3 <= 0`, `NaN`/`Inf`, coordinates outside `[-90, 90]` / `[-180, 180]`, blank IDs/customers, non-boolean flags, and unknown priorities (`priority` must be `"express"` or `"standard"`).
- **Clear separation:** Malformed inputs return `422`. Valid orders that cannot be served by the fleet return `200 OK` with `routed: false` and structured `blocking_rules`.

### 5. Untrusted CSV Data Audit
[`app/data_loader.py`](app/data_loader.py) inspects and sanitizes all CSVs at startup instead of trusting raw inputs:
- `orders.csv` row 29 (`O0028`): `weight_kg = 0`, `volume_m3 = 0.0` -> **quarantined/rejected**.
- `orders.csv` row 31 (`O0001`): duplicate `order_id` with completely different customer/coordinates -> **first row retained, duplicate rejected**.
- `trucks.csv` (`T004`, `T011`): `status = maintenance` -> **flagged as warning**, excluded by Rule 1.
- `drivers.csv` (`D001`, `D002`): `on_duty = false`; (`D007`, `D008`, `D012`, `D017`, `D023`, `D029`): `hours_driven_today = 8.5` (only 0.5h left, absorbed completely by handling time) -> **flagged as warnings**.
- All issues are exposed via `GET /fleet/audit` and summarized in `GET /health`.

### 6. Restart Durability
- State lives in SQLite (`data/routing.db` with WAL journaling) instead of in-memory Python dictionaries.
- Open assignments, completed delivery hours (`hours_driven_today`), and cancellations survive process restarts. On boot, CSV seeding only runs if the `drivers` and `trucks` tables are empty.

---

## Assumptions

1. **Unroutable HTTP Status:** Valid orders that fail routing rules return `200 OK` with `routed: false` and `status: "unroutable"` (reserving `422` strictly for schema/input validation failures and `409` for state/ID conflicts). This also keeps single and batch responses consistent.
2. **Cancelled Order Re-Routing:** Cancelling an assignment (`DELETE /assignments/{order_id}`) transitions it to `"cancelled"` and allows the same `order_id` to be routed again later if capacity frees up.
3. **Driver Availability after Completion:** Per Rule 1 & Part B (`complete`), both the truck and driver are freed from the open order upon completion, and `estimated_hours` is added to `driver.hours_driven_today` so Rule 7 accurately accounts for cumulative daily driving hours on subsequent dispatches.
4. **Initial Boot State:** `drivers.csv` and `trucks.csv` seed the fleet; `orders.csv` is audited at startup (`GET /fleet/audit`) but not pre-dispatched so the API starts ready to accept routing requests.

---

## What I Would Do Next With More Time

1. **Global Batch / Multi-Order Optimization:** Replace greedy priority-ordered matching with min-cost max-flow or MILP (e.g., OR-Tools / PuLP) over short time windows so multiple orders are globally paired to maximize total fleet fulfillment.
2. **Real Road Distances & Travel Times:** Integrate OSRM or Google Distance Matrix with caching instead of straight-line Haversine distance divided by a constant 40 km/h.
3. **Multi-Stop / Backhaul Routing & Live Driver Location:** Track live vehicle coordinates after each drop so consecutive trips don't always assume return-to-depot distances, and allow multi-parcel consolidation on under-utilized trucks.
4. **PostgreSQL + Alembic Migrations:** Swap SQLite for PostgreSQL with `SELECT ... FOR UPDATE SKIP LOCKED` for horizontal multi-instance scaling.
