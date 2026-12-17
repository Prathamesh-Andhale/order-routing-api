"""Unit tests for all 8 hard routing rules, haversine calculation, scoring, and diagnostics."""
from __future__ import annotations

from app.config import DEPOTS
from app.geo import haversine_km
from app.models import DriverSnapshot, OrderRequest, TruckSnapshot
from app.routing import check_pair_rules, compute_trip_metrics, select_best_pair


def _make_driver(**overrides) -> DriverSnapshot:
    base = dict(
        driver_id="D901",
        name="Test Driver",
        licence_class="LMV",
        hazmat_certified=False,
        depot="DEL",
        hours_driven_today=0.0,
        remaining_hours=9.0,
        on_duty=True,
        rating=4.2,
        assigned_order_id=None,
        available=True,
    )
    base.update(overrides)
    return DriverSnapshot(**base)


def _make_truck(**overrides) -> TruckSnapshot:
    base = dict(
        truck_id="T901",
        type="lcv",
        capacity_kg=2000.0,
        capacity_m3=12.0,
        gvw_kg=4500.0,
        refrigerated=False,
        hazmat_approved=False,
        depot="DEL",
        status="available",
        assigned_order_id=None,
        available=True,
    )
    base.update(overrides)
    return TruckSnapshot(**base)


def _make_order(**overrides) -> OrderRequest:
    del_lat, del_lon = DEPOTS["DEL"]
    base = dict(
        order_id="ORD-TEST-1",
        customer="Test Customer",
        pickup_lat=del_lat + 0.05,
        pickup_lon=del_lon + 0.05,
        drop_lat=del_lat + 0.15,
        drop_lon=del_lon + 0.15,
        weight_kg=500.0,
        volume_m3=3.0,
        temp_controlled=False,
        hazmat=False,
        priority="standard",
    )
    base.update(overrides)
    return OrderRequest(**base)


def test_haversine_known_distances():
    assert haversine_km(28.6139, 77.2090, 28.6139, 77.2090) == 0.0
    del_bom = haversine_km(*DEPOTS["DEL"], *DEPOTS["BOM"])
    assert 1140.0 < del_bom < 1170.0


def test_rule_1_availability_blocks_maintenance_off_duty_and_busy():
    order = _make_order()
    driver = _make_driver()
    truck = _make_truck(status="maintenance", available=False)
    res = select_best_pair(order, [driver], [truck])
    assert hasattr(res, "blocking_rules")
    assert any(b.rule_id == "RULE_1" for b in res.blocking_rules)

    # Off-duty driver blocked
    res_off_duty = select_best_pair(
        order, [_make_driver(on_duty=False, available=False)], [_make_truck()]
    )
    assert any(b.rule_id == "RULE_1" for b in res_off_duty.blocking_rules)

    # Already-assigned truck or driver blocked
    res_busy = select_best_pair(
        order,
        [_make_driver(assigned_order_id="OTHER", available=False)],
        [_make_truck()],
    )
    assert any(b.rule_id == "RULE_1" for b in res_busy.blocking_rules)


def test_rule_2_capacity_weight_and_volume_boundaries():
    driver = _make_driver()
    truck = _make_truck(capacity_kg=1000.0, capacity_m3=10.0)

    # Exact fit passes
    exact = select_best_pair(
        _make_order(weight_kg=1000.0, volume_m3=10.0), [driver], [truck]
    )
    assert hasattr(exact, "truck")

    # Overweight rejected
    heavy = select_best_pair(
        _make_order(weight_kg=1000.1, volume_m3=5.0), [driver], [truck]
    )
    assert any(b.rule_id == "RULE_2" for b in heavy.blocking_rules)

    # Over-volume rejected even when weight fits
    bulky = select_best_pair(
        _make_order(weight_kg=500.0, volume_m3=10.1), [driver], [truck]
    )
    assert any(b.rule_id == "RULE_2" for b in bulky.blocking_rules)


def test_rule_3_temp_controlled_requires_refrigerated_truck():
    order = _make_order(temp_controlled=True)
    driver = _make_driver()
    non_reefer = _make_truck(refrigerated=False)
    res_fail = select_best_pair(order, [driver], [non_reefer])
    assert any(b.rule_id == "RULE_3" for b in res_fail.blocking_rules)

    reefer = _make_truck(truck_id="T902", refrigerated=True)
    res_pass = select_best_pair(order, [driver], [non_reefer, reefer])
    assert res_pass.truck.truck_id == "T902"


def test_rule_4_hazmat_requires_both_truck_and_driver():
    order = _make_order(hazmat=True)
    non_haz_driver = _make_driver(hazmat_certified=False)
    haz_driver = _make_driver(driver_id="D902", hazmat_certified=True)
    non_haz_truck = _make_truck(hazmat_approved=False)
    haz_truck = _make_truck(truck_id="T902", hazmat_approved=True)

    # Only truck hazmat -> fails Rule 4
    r1 = select_best_pair(order, [non_haz_driver], [haz_truck])
    assert any(b.rule_id == "RULE_4" for b in r1.blocking_rules)

    # Only driver hazmat -> fails Rule 4
    r2 = select_best_pair(order, [haz_driver], [non_haz_truck])
    assert any(b.rule_id == "RULE_4" for b in r2.blocking_rules)

    # Both hazmat -> passes
    r3 = select_best_pair(order, [non_haz_driver, haz_driver], [non_haz_truck, haz_truck])
    assert r3.driver.driver_id == "D902"
    assert r3.truck.truck_id == "T902"


def test_rule_5_hmv_licence_for_gvw_above_7500():
    order = _make_order()
    lmv = _make_driver(driver_id="D_LMV", licence_class="LMV")
    hmv = _make_driver(driver_id="D_HMV", licence_class="HMV")

    # Exact 7500 kg allows LMV
    t_7500 = _make_truck(truck_id="T_7500", gvw_kg=7500.0)
    r_exact = select_best_pair(order, [lmv], [t_7500])
    assert r_exact.driver.driver_id == "D_LMV"

    # 7501 kg blocks LMV with RULE_5
    t_heavy = _make_truck(truck_id="T_HEAVY", gvw_kg=7501.0)
    r_block = select_best_pair(order, [lmv], [t_heavy])
    assert any(b.rule_id == "RULE_5" for b in r_block.blocking_rules)

    # HMV passes
    r_ok = select_best_pair(order, [lmv, hmv], [t_heavy])
    assert r_ok.driver.driver_id == "D_HMV"


def test_rule_6_same_depot_enforced():
    order = _make_order()
    del_truck = _make_truck(depot="DEL")
    bom_driver = _make_driver(depot="BOM")

    d_dp, _, _, est_h = compute_trip_metrics("DEL", order)
    violations = check_pair_rules(order, bom_driver, del_truck, d_dp, est_h)
    assert "RULE_6" in violations

    # Pair across depots cannot match via select_best_pair
    res = select_best_pair(order, [bom_driver], [del_truck])
    assert hasattr(res, "blocking_rules")


def test_rule_7_daily_driving_hours_limit():
    # Pickup = drop = DEL -> 0 km distance, 0.5h handling
    del_lat, del_lon = DEPOTS["DEL"]
    order_zero_km = _make_order(
        pickup_lat=del_lat, pickup_lon=del_lon, drop_lat=del_lat, drop_lon=del_lon
    )
    truck = _make_truck()

    # 8.5h + 0.5h = 9.0h exact limit passes
    d_exact = _make_driver(hours_driven_today=8.5, remaining_hours=0.5)
    assert select_best_pair(order_zero_km, [d_exact], [truck]).estimated_hours == 0.5

    # Real non-zero trip with 8.5h driver exceeds 9.0h and fails RULE_7
    order_short = _make_order()
    res_fail = select_best_pair(order_short, [d_exact], [truck])
    assert any(b.rule_id == "RULE_7" for b in res_fail.blocking_rules)


def test_rule_8_pickup_within_100km_of_depot():
    del_lat, del_lon = DEPOTS["DEL"]
    # ~1.05 deg lat is ~116.7 km north of DEL
    far_order = _make_order(
        pickup_lat=del_lat + 1.05,
        pickup_lon=del_lon,
        drop_lat=del_lat + 1.1,
        drop_lon=del_lon,
    )
    res_fail = select_best_pair(far_order, [_make_driver()], [_make_truck()])
    assert [b.rule_id for b in res_fail.blocking_rules] == ["RULE_8"]

    # ~0.85 deg lat is ~94.5 km north of DEL -> passes
    near_order = _make_order(
        pickup_lat=del_lat + 0.85,
        pickup_lon=del_lon,
        drop_lat=del_lat + 0.90,
        drop_lon=del_lon,
    )
    res_pass = select_best_pair(near_order, [_make_driver()], [_make_truck()])
    assert res_pass.depot == "DEL"


def test_scoring_preferences_preserve_scarce_assets_and_favor_express_rating():
    order_small = _make_order(weight_kg=200.0, volume_m3=1.0, priority="standard")
    mini = _make_truck(truck_id="T_MINI", type="mini", capacity_kg=750.0, capacity_m3=4.0, gvw_kg=1800.0)
    big = _make_truck(truck_id="T_20FT", type="20ft", capacity_kg=7000.0, capacity_m3=38.0, gvw_kg=12000.0, hazmat_approved=True)
    reefer = _make_truck(truck_id="T_REEF", type="reefer", capacity_kg=3000.0, capacity_m3=18.0, gvw_kg=7400.0, refrigerated=True)

    d_lmv = _make_driver(driver_id="D_LMV", licence_class="LMV", hazmat_certified=False, rating=4.0)
    d_hmv_haz = _make_driver(driver_id="D_HMV", licence_class="HMV", hazmat_certified=True, rating=4.8)

    res = select_best_pair(order_small, [d_lmv, d_hmv_haz], [big, reefer, mini])
    assert res.truck.truck_id == "T_MINI"
    assert res.driver.driver_id == "D_LMV"

    # Express order with equal-tier drivers chooses the higher-rated driver
    order_express = _make_order(weight_kg=200.0, volume_m3=1.0, priority="express")
    d_low = _make_driver(driver_id="D_LOW", rating=3.5, hours_driven_today=0.0)
    d_high = _make_driver(driver_id="D_HIGH", rating=4.9, hours_driven_today=0.0)
    res_exp = select_best_pair(order_express, [d_low, d_high], [mini])
    assert res_exp.driver.driver_id == "D_HIGH"
