"""Pure routing engine: 8 hard rules, scoring model, batch ordering, and failure diagnostics."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass

from app.config import (
    AVERAGE_SPEED_KMH,
    DEPOTS,
    HANDLING_HOURS,
    HMV_GVW_THRESHOLD_KG,
    MAX_DAILY_HOURS,
    MAX_PICKUP_DISTANCE_KM,
)
from app.geo import haversine_km
from app.models import (
    BlockingRuleDetail,
    DepotDiagnostic,
    DistanceBreakdown,
    DriverSnapshot,
    OrderRequest,
    ScoreBreakdown,
    TruckSnapshot,
)

RULE_METADATA: dict[str, tuple[str, str]] = {
    "RULE_1": (
        "availability",
        "Truck must be available and driver on_duty, with neither assigned to an open order.",
    ),
    "RULE_2": (
        "truck_capacity",
        "Truck capacity_kg >= order weight_kg and capacity_m3 >= order volume_m3.",
    ),
    "RULE_3": (
        "temperature_control",
        "Temperature-controlled orders require a refrigerated truck.",
    ),
    "RULE_4": (
        "hazmat_certification",
        "Hazmat orders require both a hazmat_approved truck and a hazmat_certified driver.",
    ),
    "RULE_5": (
        "hmv_licence",
        "Trucks with gvw_kg > 7,500 kg require a driver with an HMV licence.",
    ),
    "RULE_6": (
        "same_depot",
        "Driver and truck must belong to the same home depot.",
    ),
    "RULE_7": (
        "daily_driving_hours",
        "Driver hours_driven_today + estimated trip hours must not exceed 9.0 hours.",
    ),
    "RULE_8": (
        "pickup_within_100km",
        "Order pickup location must be within 100 km of the serving depot.",
    ),
}


@dataclass(frozen=True)
class CandidateMatch:
    """A valid (depot, driver, truck) assignment candidate with score and explanation."""

    depot: str
    driver: DriverSnapshot
    truck: TruckSnapshot
    distance: DistanceBreakdown
    estimated_hours: float
    score_breakdown: ScoreBreakdown
    reason: str


@dataclass(frozen=True)
class UnroutableDiagnosis:
    """Detailed explanation when no valid (driver, truck) pair exists."""

    reason: str
    blocking_rules: list[BlockingRuleDetail]
    depot_diagnostics: list[DepotDiagnostic]


def compute_trip_metrics(depot: str, order: OrderRequest) -> tuple[float, float, float, float]:
    """Return (depot_to_pickup_km, pickup_to_drop_km, total_km, estimated_hours)."""
    depot_lat, depot_lon = DEPOTS[depot]
    depot_to_pickup = haversine_km(depot_lat, depot_lon, order.pickup_lat, order.pickup_lon)
    pickup_to_drop = haversine_km(
        order.pickup_lat, order.pickup_lon, order.drop_lat, order.drop_lon
    )
    total_km = depot_to_pickup + pickup_to_drop
    estimated_hours = total_km / AVERAGE_SPEED_KMH + HANDLING_HOURS
    return depot_to_pickup, pickup_to_drop, total_km, estimated_hours


def check_pair_rules(
    order: OrderRequest,
    driver: DriverSnapshot,
    truck: TruckSnapshot,
    depot_to_pickup_km: float,
    estimated_hours: float,
) -> list[str]:
    """Return list of violated rule IDs for a (driver, truck) pair (empty list means valid)."""
    violations: list[str] = []

    # Rule 1: Availability and exclusivity
    if (
        truck.status != "available"
        or truck.assigned_order_id is not None
        or not driver.on_duty
        or driver.assigned_order_id is not None
    ):
        violations.append("RULE_1")

    # Rule 2: Capacity
    if truck.capacity_kg < order.weight_kg or truck.capacity_m3 < order.volume_m3:
        violations.append("RULE_2")

    # Rule 3: Temperature control
    if order.temp_controlled and not truck.refrigerated:
        violations.append("RULE_3")

    # Rule 4: Hazmat
    if order.hazmat and (not truck.hazmat_approved or not driver.hazmat_certified):
        violations.append("RULE_4")

    # Rule 5: HMV licence for heavy trucks
    if truck.gvw_kg > HMV_GVW_THRESHOLD_KG and driver.licence_class != "HMV":
        violations.append("RULE_5")

    # Rule 6: Same depot
    if driver.depot != truck.depot or truck.depot not in DEPOTS:
        violations.append("RULE_6")

    # Rule 7: 9-hour daily driving limit
    if driver.hours_driven_today + estimated_hours > MAX_DAILY_HOURS:
        violations.append("RULE_7")

    # Rule 8: Pickup within 100 km of depot
    if depot_to_pickup_km > MAX_PICKUP_DISTANCE_KM:
        violations.append("RULE_8")

    return violations


def score_candidate(
    order: OrderRequest,
    driver: DriverSnapshot,
    truck: TruckSnapshot,
    depot_to_pickup_km: float,
    estimated_hours: float,
) -> ScoreBreakdown:
    """Compute a transparent multi-factor score (higher is better) for a valid pair."""
    w_util = min(1.0, order.weight_kg / truck.capacity_kg)
    v_util = min(1.0, order.volume_m3 / truck.capacity_m3)
    fit_ratio = 0.7 * max(w_util, v_util) + 0.3 * min(w_util, v_util)

    kg_scale = max(7000.0, truck.capacity_kg)
    m3_scale = max(38.0, truck.capacity_m3)
    excess_kg = max(0.0, truck.capacity_kg - order.weight_kg) / kg_scale
    excess_m3 = max(0.0, truck.capacity_m3 - order.volume_m3) / m3_scale
    excess_ratio = min(1.0, 0.6 * excess_kg + 0.4 * excess_m3)

    capacity_fit_score = round(40.0 * (0.5 * fit_ratio + 0.5 * (1.0 - excess_ratio)), 3)

    rating_norm = max(0.0, min(1.0, (driver.rating - 1.0) / 4.0))
    remaining_after = max(
        0.0, MAX_DAILY_HOURS - (driver.hours_driven_today + estimated_hours)
    )
    headroom_norm = remaining_after / MAX_DAILY_HOURS

    if order.priority == "express":
        driver_quality_score = round(25.0 * rating_norm, 3)
        shift_headroom_score = round(10.0 * headroom_norm, 3)
    else:
        driver_quality_score = round(8.0 * rating_norm, 3)
        shift_headroom_score = round(12.0 * headroom_norm, 3)

    depot_proximity_score = round(
        10.0 * max(0.0, 1.0 - depot_to_pickup_km / MAX_PICKUP_DISTANCE_KM), 3
    )

    penalty = 0.0
    if not order.temp_controlled and truck.refrigerated:
        penalty += 25.0
    if not order.hazmat and truck.hazmat_approved:
        penalty += 12.0
    if not order.hazmat and driver.hazmat_certified:
        penalty += 20.0
    if truck.gvw_kg <= HMV_GVW_THRESHOLD_KG and driver.licence_class == "HMV":
        penalty += 5.0

    total_score = round(
        capacity_fit_score
        + driver_quality_score
        + shift_headroom_score
        + depot_proximity_score
        - penalty,
        3,
    )

    return ScoreBreakdown(
        capacity_fit_score=capacity_fit_score,
        driver_quality_score=driver_quality_score,
        shift_headroom_score=shift_headroom_score,
        depot_proximity_score=depot_proximity_score,
        capability_preservation_penalty=round(penalty, 3),
        total_score=total_score,
    )


def _build_selection_reason(
    order: OrderRequest,
    depot: str,
    driver: DriverSnapshot,
    truck: TruckSnapshot,
    depot_to_pickup_km: float,
    estimated_hours: float,
    breakdown: ScoreBreakdown,
) -> str:
    w_pct = (order.weight_kg / truck.capacity_kg) * 100.0
    v_pct = (order.volume_m3 / truck.capacity_m3) * 100.0

    preserved: list[str] = []
    if not order.temp_controlled and not truck.refrigerated:
        preserved.append("non-refrigerated truck preserves reefers")
    if not order.hazmat and not driver.hazmat_certified:
        preserved.append("non-hazmat driver preserves hazmat certification")
    if truck.gvw_kg <= HMV_GVW_THRESHOLD_KG and driver.licence_class == "LMV":
        preserved.append("LMV driver preserves HMV drivers for heavy trucks")

    priority_note = (
        f"prioritised rating {driver.rating:.1f}/5.0 for express order"
        if order.priority == "express"
        else f"balanced shift load ({driver.hours_driven_today:.1f}h driven before trip, "
        f"{estimated_hours:.2f}h est., rating {driver.rating:.1f}/5.0)"
    )

    preservation_note = (
        f"; {'; '.join(preserved)}" if preserved else ""
    )
    return (
        f"Depot {depot} ({depot_to_pickup_km:.1f} km from pickup): "
        f"truck {truck.truck_id} ({truck.type}, {w_pct:.0f}% weight / {v_pct:.0f}% volume fit) "
        f"+ driver {driver.driver_id} ({driver.name}, {driver.licence_class}, {priority_note})"
        f"{preservation_note} [score={breakdown.total_score:.2f}]."
    )


def _sort_key(candidate: CandidateMatch) -> tuple:
    return (
        -candidate.score_breakdown.total_score,
        candidate.distance.depot_to_pickup_km,
        candidate.truck.capacity_kg,
        -candidate.driver.rating,
        candidate.driver.driver_id,
        candidate.truck.truck_id,
    )


def select_best_pair(
    order: OrderRequest,
    drivers: list[DriverSnapshot],
    trucks: list[TruckSnapshot],
) -> CandidateMatch | UnroutableDiagnosis:
    """Find the highest-scoring valid (driver, truck) pair or return detailed diagnostics."""
    drivers_by_depot: dict[str, list[DriverSnapshot]] = {depot: [] for depot in DEPOTS}
    for driver in drivers:
        if driver.depot in drivers_by_depot:
            drivers_by_depot[driver.depot].append(driver)

    trucks_by_depot: dict[str, list[TruckSnapshot]] = {depot: [] for depot in DEPOTS}
    for truck in trucks:
        if truck.depot in trucks_by_depot:
            trucks_by_depot[truck.depot].append(truck)

    candidates: list[CandidateMatch] = []

    for depot in DEPOTS:
        depot_to_pickup, pickup_to_drop, total_km, est_hours = compute_trip_metrics(
            depot, order
        )
        if depot_to_pickup > MAX_PICKUP_DISTANCE_KM:
            continue

        for truck in trucks_by_depot[depot]:
            for driver in drivers_by_depot[depot]:
                if check_pair_rules(order, driver, truck, depot_to_pickup, est_hours):
                    continue
                breakdown = score_candidate(
                    order, driver, truck, depot_to_pickup, est_hours
                )
                reason = _build_selection_reason(
                    order, depot, driver, truck, depot_to_pickup, est_hours, breakdown
                )
                candidates.append(
                    CandidateMatch(
                        depot=depot,
                        driver=driver,
                        truck=truck,
                        distance=DistanceBreakdown(
                            depot_to_pickup_km=round(depot_to_pickup, 2),
                            pickup_to_drop_km=round(pickup_to_drop, 2),
                            total_km=round(total_km, 2),
                        ),
                        estimated_hours=round(est_hours, 2),
                        score_breakdown=breakdown,
                        reason=reason,
                    )
                )

    if candidates:
        candidates.sort(key=_sort_key)
        return candidates[0]

    return diagnose_unroutable(order, drivers_by_depot, trucks_by_depot)


def _check_truck_for_order(order: OrderRequest, truck: TruckSnapshot) -> list[str]:
    """Return rule IDs eliminating a truck regardless of driver pairing."""
    failed: list[str] = []
    if truck.status != "available" or truck.assigned_order_id is not None:
        failed.append("RULE_1")
    if truck.capacity_kg < order.weight_kg or truck.capacity_m3 < order.volume_m3:
        failed.append("RULE_2")
    if order.temp_controlled and not truck.refrigerated:
        failed.append("RULE_3")
    if order.hazmat and not truck.hazmat_approved:
        failed.append("RULE_4")
    return failed


def _check_driver_for_order(
    order: OrderRequest, driver: DriverSnapshot, estimated_hours: float
) -> list[str]:
    """Return rule IDs eliminating a driver regardless of truck pairing."""
    failed: list[str] = []
    if not driver.on_duty or driver.assigned_order_id is not None:
        failed.append("RULE_1")
    if order.hazmat and not driver.hazmat_certified:
        failed.append("RULE_4")
    if driver.hours_driven_today + estimated_hours > MAX_DAILY_HOURS:
        failed.append("RULE_7")
    return failed


def diagnose_unroutable(
    order: OrderRequest,
    drivers_by_depot: dict[str, list[DriverSnapshot]],
    trucks_by_depot: dict[str, list[TruckSnapshot]],
) -> UnroutableDiagnosis:
    """Produce accurate rule-level diagnostics explaining why an order could not be routed."""
    depot_diagnostics: list[DepotDiagnostic] = []
    reachable_rule_counts: Counter[str] = Counter()
    reachable_depots: list[DepotDiagnostic] = []

    for depot in DEPOTS:
        depot_to_pickup, _, _, est_hours = compute_trip_metrics(depot, order)
        within_100km = depot_to_pickup <= MAX_PICKUP_DISTANCE_KM

        if not within_100km:
            depot_diagnostics.append(
                DepotDiagnostic(
                    depot=depot,
                    distance_to_pickup_km=round(depot_to_pickup, 2),
                    within_100km=False,
                    estimated_trip_hours=round(est_hours, 2),
                    elimination_reasons=[
                        f"Pickup is {depot_to_pickup:.1f} km from {depot} (> {MAX_PICKUP_DISTANCE_KM:.0f} km limit, RULE_8)."
                    ],
                )
            )
            continue

        depot_trucks = trucks_by_depot[depot]
        depot_drivers = drivers_by_depot[depot]
        eligible_trucks: list[TruckSnapshot] = []
        eligible_drivers: list[DriverSnapshot] = []
        truck_rule_counts: Counter[str] = Counter()
        driver_rule_counts: Counter[str] = Counter()

        for truck in depot_trucks:
            t_fails = _check_truck_for_order(order, truck)
            if not t_fails:
                eligible_trucks.append(truck)
            else:
                for rule_id in t_fails:
                    truck_rule_counts[rule_id] += 1

        for driver in depot_drivers:
            d_fails = _check_driver_for_order(order, driver, est_hours)
            if not d_fails:
                eligible_drivers.append(driver)
            else:
                for rule_id in d_fails:
                    driver_rule_counts[rule_id] += 1

        # Determine the exact bottleneck at this reachable depot.
        reasons: list[str] = []
        local_rule_counts: Counter[str] = Counter()

        if not eligible_trucks:
            local_rule_counts.update(truck_rule_counts)
            reasons.append(
                f"0/{len(depot_trucks)} trucks at {depot} qualify "
                f"({_format_counts(truck_rule_counts)})."
            )
        if not eligible_drivers:
            local_rule_counts.update(driver_rule_counts)
            reasons.append(
                f"0/{len(depot_drivers)} drivers at {depot} qualify for {est_hours:.2f}h trip "
                f"({_format_counts(driver_rule_counts)})."
            )
        if eligible_trucks and eligible_drivers:
            # Both pools are non-empty, so only cross-entity Rule 5 (HMV licence) can block pairing.
            hmv_blocks = sum(
                1
                for t in eligible_trucks
                for d in eligible_drivers
                if t.gvw_kg > HMV_GVW_THRESHOLD_KG and d.licence_class != "HMV"
            )
            if hmv_blocks > 0:
                local_rule_counts["RULE_5"] += hmv_blocks
                reasons.append(
                    f"{len(eligible_trucks)} truck(s) require HMV (>7,500 kg GVW) but "
                    f"none of the {len(eligible_drivers)} eligible driver(s) hold HMV (RULE_5)."
                )

        reachable_rule_counts.update(local_rule_counts)
        diag = DepotDiagnostic(
            depot=depot,
            distance_to_pickup_km=round(depot_to_pickup, 2),
            within_100km=True,
            estimated_trip_hours=round(est_hours, 2),
            eligible_trucks_count=len(eligible_trucks),
            eligible_drivers_count=len(eligible_drivers),
            valid_pairs_count=0,
            elimination_reasons=reasons,
        )
        depot_diagnostics.append(diag)
        reachable_depots.append(diag)

    depot_diagnostics.sort(key=lambda d: d.distance_to_pickup_km)

    if not reachable_depots:
        nearest = depot_diagnostics[0]
        rule_name, rule_desc = RULE_METADATA["RULE_8"]
        blocking_rules = [
            BlockingRuleDetail(
                rule_id="RULE_8",
                rule_name=rule_name,
                description=rule_desc,
                affected_candidates=len(DEPOTS),
            )
        ]
        summary = (
            f"Cannot route order {order.order_id}: pickup is outside the 100 km radius of all depots "
            f"(nearest is {nearest.depot} at {nearest.distance_to_pickup_km:.1f} km, RULE_8)."
        )
        return UnroutableDiagnosis(
            reason=summary,
            blocking_rules=blocking_rules,
            depot_diagnostics=depot_diagnostics,
        )

    blocking_rules = [
        BlockingRuleDetail(
            rule_id=rule_id,
            rule_name=RULE_METADATA[rule_id][0],
            description=RULE_METADATA[rule_id][1],
            affected_candidates=count,
        )
        for rule_id, count in sorted(
            reachable_rule_counts.items(), key=lambda kv: (-kv[1], kv[0])
        )
    ]

    primary_diag = min(reachable_depots, key=lambda d: d.distance_to_pickup_km)
    detail_str = " ".join(primary_diag.elimination_reasons)
    summary = (
        f"Cannot route order {order.order_id} from reachable depot {primary_diag.depot} "
        f"({primary_diag.distance_to_pickup_km:.1f} km away): {detail_str}"
    )
    return UnroutableDiagnosis(
        reason=summary,
        blocking_rules=blocking_rules,
        depot_diagnostics=depot_diagnostics,
    )


def _format_counts(counts: Counter[str]) -> str:
    return ", ".join(
        f"{rule_id} ({RULE_METADATA[rule_id][0]}): {cnt}"
        for rule_id, cnt in sorted(counts.items())
    )


def sort_batch_orders(orders: list[OrderRequest]) -> list[tuple[int, OrderRequest]]:
    """Order a batch for dispatching: express first, constrained/heavy orders before flexible parcels."""

    def batch_key(item: tuple[int, OrderRequest]) -> tuple:
        idx, order = item
        priority_rank = 0 if order.priority == "express" else 1
        constraint_scarcity = -(
            (2 if order.temp_controlled and order.hazmat else 0)
            + (1 if order.temp_controlled else 0)
            + (1 if order.hazmat else 0)
        )
        capacity_pressure = -max(order.weight_kg / 7000.0, order.volume_m3 / 38.0)
        return (priority_rank, constraint_scarcity, capacity_pressure, idx)

    return sorted(enumerate(orders), key=batch_key)
