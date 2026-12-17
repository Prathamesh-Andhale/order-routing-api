"""Integration tests for FastAPI endpoints, idempotency, concurrency, lifecycle, and persistence."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import DEPOTS, Settings
from app.main import create_app


def _sample_order(order_id: str = "ORD-100", **overrides) -> dict:
    del_lat, del_lon = DEPOTS["DEL"]
    payload = {
        "order_id": order_id,
        "customer": "Acme Logistics",
        "pickup_lat": del_lat + 0.05,
        "pickup_lon": del_lon + 0.05,
        "drop_lat": del_lat + 0.15,
        "drop_lon": del_lon + 0.15,
        "weight_kg": 400.0,
        "volume_m3": 2.0,
        "temp_controlled": False,
        "hazmat": False,
        "priority": "standard",
    }
    payload.update(overrides)
    return payload


def test_health_and_fleet_listing_and_filters(client: TestClient):
    resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["fleet"]["drivers_total"] == 30
    assert body["fleet"]["trucks_total"] == 32
    assert body["fleet"]["drivers_available"] == 28  # D001, D002 off duty
    assert body["fleet"]["trucks_available"] == 30   # T004, T011 maintenance

    drivers_avail = client.get("/drivers?available_only=true")
    assert drivers_avail.status_code == 200
    assert len(drivers_avail.json()) == 28
    assert all(d["available"] for d in drivers_avail.json())

    trucks_avail = client.get("/trucks?available_only=true&depot=DEL")
    assert trucks_avail.status_code == 200
    assert all(t["depot"] == "DEL" and t["available"] for t in trucks_avail.json())

    bad_depot = client.get("/trucks?depot=XYZ")
    assert bad_depot.status_code == 422

    audit = client.get("/fleet/audit")
    assert audit.status_code == 200
    assert audit.json()["orders_rejected"] == 2


def test_route_order_success_and_idempotent_retry_and_conflict(client: TestClient):
    order = _sample_order("ORD-RETRY-1")
    r1 = client.post("/orders/route", json=order)
    assert r1.status_code == 200
    data1 = r1.json()
    assert data1["routed"] is True
    assert data1["status"] == "assigned"
    assert data1["idempotent_replay"] is False
    assert data1["estimated_hours"] > 0.5
    assert data1["distance_km"]["total_km"] > 0
    assert data1["reason"]

    # Retry with exact same payload -> idempotent replay, same driver and truck
    r2 = client.post("/orders/route", json=order)
    assert r2.status_code == 200
    data2 = r2.json()
    assert data2["idempotent_replay"] is True
    assert data2["driver"]["driver_id"] == data1["driver"]["driver_id"]
    assert data2["truck"]["truck_id"] == data1["truck"]["truck_id"]

    # Still only 1 open assignment
    assignments = client.get("/assignments").json()
    assert len(assignments) == 1

    # Retrying same order_id with changed payload -> 409 Conflict
    mutated = dict(order, weight_kg=999.0)
    r3 = client.post("/orders/route", json=mutated)
    assert r3.status_code == 409


def test_unroutable_order_returns_clear_blocking_rules(client: TestClient):
    # O0027-like: BOM temp_controlled + hazmat -> no hazmat-certified driver at BOM
    bom_lat, bom_lon = DEPOTS["BOM"]
    unroutable = _sample_order(
        "ORD-UNROUTABLE-1",
        pickup_lat=bom_lat,
        pickup_lon=bom_lon,
        drop_lat=bom_lat + 0.1,
        drop_lon=bom_lon + 0.05,
        weight_kg=500.0,
        volume_m3=2.0,
        temp_controlled=True,
        hazmat=True,
        priority="express",
    )
    resp = client.post("/orders/route", json=unroutable)
    assert resp.status_code == 200
    data = resp.json()
    assert data["routed"] is False
    assert data["status"] == "unroutable"
    assert any(b["rule_id"] == "RULE_4" for b in data["blocking_rules"])
    assert "BOM" in data["reason"]


def test_bad_input_validation_errors(client: TestClient):
    # Zero weight
    r_zero = client.post("/orders/route", json=_sample_order(weight_kg=0))
    assert r_zero.status_code == 422

    # Unknown priority
    r_prio = client.post("/orders/route", json=_sample_order(priority="super_fast"))
    assert r_prio.status_code == 422

    # Out-of-range coordinates
    r_geo = client.post("/orders/route", json=_sample_order(pickup_lat=120.0))
    assert r_geo.status_code == 422

    # Missing required field
    incomplete = _sample_order()
    del incomplete["customer"]
    r_missing = client.post("/orders/route", json=incomplete)
    assert r_missing.status_code == 422


def test_cancel_and_complete_lifecycle_flows(client: TestClient):
    order = _sample_order("ORD-LIFE-1")
    routed = client.post("/orders/route", json=order).json()
    driver_id = routed["driver"]["driver_id"]
    truck_id = routed["truck"]["truck_id"]

    # Confirm driver and truck are unavailable while assigned
    avail_driver_ids = {d["driver_id"] for d in client.get("/drivers?available_only=true").json()}
    avail_truck_ids = {t["truck_id"] for t in client.get("/trucks?available_only=true").json()}
    assert driver_id not in avail_driver_ids
    assert truck_id not in avail_truck_ids

    # Cancel frees both driver and truck
    cancel_resp = client.delete("/assignments/ORD-LIFE-1")
    assert cancel_resp.status_code == 200
    assert cancel_resp.json()["freed_driver_id"] == driver_id
    assert cancel_resp.json()["freed_truck_id"] == truck_id

    avail_driver_ids = {d["driver_id"] for d in client.get("/drivers?available_only=true").json()}
    avail_truck_ids = {t["truck_id"] for t in client.get("/trucks?available_only=true").json()}
    assert driver_id in avail_driver_ids
    assert truck_id in avail_truck_ids

    # Cannot complete a cancelled assignment
    assert client.post("/assignments/ORD-LIFE-1/complete").status_code == 409

    # Re-route and complete
    routed2 = client.post("/orders/route", json=order).json()
    driver2_id = routed2["driver"]["driver_id"]
    truck2_id = routed2["truck"]["truck_id"]
    hours_before = next(
        d["hours_driven_today"]
        for d in client.get("/drivers").json()
        if d["driver_id"] == driver2_id
    )
    est_hours = routed2["estimated_hours"]

    comp1 = client.post("/assignments/ORD-LIFE-1/complete")
    assert comp1.status_code == 200
    assert comp1.json()["freed_truck_id"] == truck2_id
    assert comp1.json()["hours_added"] == est_hours
    assert comp1.json()["driver_hours_driven_today"] == round(hours_before + est_hours, 2)

    # Idempotent complete retry must NOT add hours a second time
    comp2 = client.post("/assignments/ORD-LIFE-1/complete")
    assert comp2.status_code == 200
    assert comp2.json()["already_completed"] is True
    assert comp2.json()["hours_added"] == 0.0
    assert comp2.json()["driver_hours_driven_today"] == round(hours_before + est_hours, 2)

    # Cannot cancel a completed assignment
    assert client.delete("/assignments/ORD-LIFE-1").status_code == 409

    # Unknown assignment returns 404
    assert client.get("/assignments/DOES-NOT-EXIST").status_code == 404
    assert client.delete("/assignments/DOES-NOT-EXIST").status_code == 404
    assert client.post("/assignments/DOES-NOT-EXIST/complete").status_code == 404


def test_cancel_idempotency_and_batch_raw_list_and_duplicate_conflict(client: TestClient):
    # Raw list format works seamlessly on /orders/route-batch
    o1 = _sample_order("RAW-1")
    o1_conflict = _sample_order("RAW-1", weight_kg=555.0)
    resp = client.post("/orders/route-batch", json=[o1, o1_conflict])
    assert resp.status_code == 200
    body = resp.json()
    assert body["assigned_count"] == 1
    assert body["conflict_count"] == 1

    # Cancelling twice is idempotent and does not error
    c1 = client.delete("/assignments/RAW-1")
    assert c1.status_code == 200
    assert c1.json()["already_cancelled"] is False
    c2 = client.delete("/assignments/RAW-1")
    assert c2.status_code == 200
    assert c2.json()["already_cancelled"] is True



def test_batch_routing_prioritizes_express_and_heavy_orders(client: TestClient):
    # BLR has exactly one 20ft truck (T022: 7000 kg, 38 m3).
    # Put a small standard parcel FIRST in input list and a 6800 kg express order SECOND.
    # Batch ordering must process the heavy express order first so it secures T022.
    blr_lat, blr_lon = DEPOTS["BLR"]
    small_standard = _sample_order(
        "BATCH-SMALL",
        pickup_lat=blr_lat,
        pickup_lon=blr_lon,
        drop_lat=blr_lat + 0.05,
        drop_lon=blr_lon + 0.05,
        weight_kg=300.0,
        volume_m3=1.5,
        priority="standard",
    )
    heavy_express = _sample_order(
        "BATCH-HEAVY",
        pickup_lat=blr_lat,
        pickup_lon=blr_lon,
        drop_lat=blr_lat + 0.05,
        drop_lon=blr_lon + 0.05,
        weight_kg=6800.0,
        volume_m3=36.0,
        priority="express",
    )
    # Also test a second heavy order competing for the lone T022 (becomes unroutable)
    heavy_competing = _sample_order(
        "BATCH-HEAVY-2",
        pickup_lat=blr_lat,
        pickup_lon=blr_lon,
        drop_lat=blr_lat + 0.05,
        drop_lon=blr_lon + 0.05,
        weight_kg=6700.0,
        volume_m3=35.0,
        priority="standard",
    )

    resp = client.post(
        "/orders/route-batch",
        json={"orders": [small_standard, heavy_competing, heavy_express]},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["processing_order"][0] == "BATCH-HEAVY"
    assert body["assigned_count"] == 2
    assert body["unroutable_count"] == 1

    by_id = {item["order_id"]: item for item in body["results"]}
    assert by_id["BATCH-HEAVY"]["assignment"]["truck"]["truck_id"] == "T022"
    assert by_id["BATCH-SMALL"]["routed"] is True
    assert by_id["BATCH-HEAVY-2"]["routed"] is False


def test_concurrent_requests_never_double_book_resources(client: TestClient):
    # BLR has only ONE 20ft truck (T022). Fire 6 concurrent orders requiring 6800 kg.
    blr_lat, blr_lon = DEPOTS["BLR"]
    orders = [
        _sample_order(
            f"CONC-{i}",
            pickup_lat=blr_lat,
            pickup_lon=blr_lon,
            drop_lat=blr_lat + 0.05,
            drop_lon=blr_lon + 0.05,
            weight_kg=6800.0,
            volume_m3=35.0,
            priority="standard",
        )
        for i in range(6)
    ]

    with ThreadPoolExecutor(max_workers=6) as pool:
        responses = list(pool.map(lambda o: client.post("/orders/route", json=o), orders))

    assert all(r.status_code == 200 for r in responses)
    routed = [r.json() for r in responses if r.json()["routed"] is True]
    unrouted = [r.json() for r in responses if r.json()["routed"] is False]

    # Exactly one request may acquire T022
    assert len(routed) == 1
    assert routed[0]["truck"]["truck_id"] == "T022"
    assert len(unrouted) == 5

    # Verify assignments table consistency
    open_assignments = client.get("/assignments?status=assigned").json()
    assert len(open_assignments) == 1


def test_restart_persistence_preserves_assignments_and_driver_hours(
    sample_data_dir: Path, tmp_path: Path
):
    db_path = tmp_path / "persistent.db"
    settings = Settings(data_dir=sample_data_dir, db_path=db_path)

    with TestClient(create_app(settings)) as c1:
        r1 = c1.post("/orders/route", json=_sample_order("ORD-PERSIST-1"))
        assert r1.status_code == 200
        driver_id = r1.json()["driver"]["driver_id"]
        est_hours = r1.json()["estimated_hours"]
        r2 = c1.post("/orders/route", json=_sample_order("ORD-PERSIST-2"))
        assert r2.status_code == 200
        assert c1.post("/assignments/ORD-PERSIST-1/complete").status_code == 200

    # Simulate service restart with a brand new FastAPI app instance on the same DB
    with TestClient(create_app(settings)) as c2:
        a1 = c2.get("/assignments/ORD-PERSIST-1")
        assert a1.status_code == 200
        assert a1.json()["status"] == "completed"

        a2 = c2.get("/assignments/ORD-PERSIST-2")
        assert a2.status_code == 200
        assert a2.json()["status"] == "assigned"

        # Driver hours from completed order survived restart
        d1 = next(d for d in c2.get("/drivers").json() if d["driver_id"] == driver_id)
        assert d1["hours_driven_today"] >= est_hours

        # Retrying ORD-PERSIST-2 after restart still replays idempotently
        replay = c2.post("/orders/route", json=_sample_order("ORD-PERSIST-2"))
        assert replay.status_code == 200
        assert replay.json()["idempotent_replay"] is True
