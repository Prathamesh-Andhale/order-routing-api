"""Defensive CSV loader and untrusted-data auditor."""
from __future__ import annotations

import csv
import math
from dataclasses import dataclass
from pathlib import Path

from app.config import (
    DEPOTS,
    MAX_DAILY_HOURS,
    VALID_LICENCE_CLASSES,
    VALID_PRIORITIES,
    VALID_TRUCK_STATUSES,
)
from app.models import AuditIssue, OrderRequest

REQUIRED_DRIVER_COLUMNS = {
    "driver_id",
    "name",
    "licence_class",
    "hazmat_certified",
    "depot",
    "hours_driven_today",
    "on_duty",
    "rating",
}
REQUIRED_TRUCK_COLUMNS = {
    "truck_id",
    "type",
    "capacity_kg",
    "capacity_m3",
    "gvw_kg",
    "refrigerated",
    "hazmat_approved",
    "depot",
    "status",
}
REQUIRED_ORDER_COLUMNS = {
    "order_id",
    "customer",
    "pickup_lat",
    "pickup_lon",
    "drop_lat",
    "drop_lon",
    "weight_kg",
    "volume_m3",
    "temp_controlled",
    "hazmat",
    "priority",
}


@dataclass(frozen=True)
class DriverRow:
    driver_id: str
    name: str
    licence_class: str
    hazmat_certified: bool
    depot: str
    hours_driven_today: float
    on_duty: bool
    rating: float


@dataclass(frozen=True)
class TruckRow:
    truck_id: str
    type: str
    capacity_kg: float
    capacity_m3: float
    gvw_kg: float
    refrigerated: bool
    hazmat_approved: bool
    depot: str
    status: str


@dataclass(frozen=True)
class LoadedDataset:
    drivers: list[DriverRow]
    trucks: list[TruckRow]
    orders: list[OrderRequest]
    issues: list[AuditIssue]
    drivers_rejected: int
    trucks_rejected: int
    orders_rejected: int


def _parse_bool(raw: str, field_name: str) -> bool:
    normalized = raw.strip().lower()
    if normalized in {"true", "1", "yes"}:
        return True
    if normalized in {"false", "0", "no"}:
        return False
    raise ValueError(f"Invalid boolean for '{field_name}': {raw!r}")


def _parse_finite_float(raw: str, field_name: str) -> float:
    try:
        value = float(raw.strip())
    except (ValueError, TypeError) as exc:
        raise ValueError(f"Invalid number for '{field_name}': {raw!r}") from exc
    if not math.isfinite(value):
        raise ValueError(f"Non-finite number for '{field_name}': {raw!r}")
    return value


def _read_csv_rows(path: Path, required_columns: set[str]) -> list[tuple[int, dict[str, str]]]:
    if not path.exists():
        raise FileNotFoundError(f"Required CSV file not found: {path}")
    with path.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        if reader.fieldnames is None:
            raise ValueError(f"CSV file is empty: {path}")
        cleaned_fields = [name.strip() if name else "" for name in reader.fieldnames]
        missing = required_columns - set(cleaned_fields)
        if missing:
            raise ValueError(f"CSV {path.name} missing columns: {sorted(missing)}")
        rows: list[tuple[int, dict[str, str]]] = []
        for row_num, raw_row in enumerate(reader, start=2):
            cleaned = {
                (k.strip() if k else ""): (v.strip() if isinstance(v, str) else "")
                for k, v in raw_row.items()
                if k is not None
            }
            rows.append((row_num, cleaned))
        return rows


def load_drivers_csv(path: Path) -> tuple[list[DriverRow], list[AuditIssue], int]:
    """Load and validate drivers.csv, quarantining malformed or duplicate rows."""
    issues: list[AuditIssue] = []
    drivers: list[DriverRow] = []
    seen_ids: set[str] = set()
    rejected = 0

    for row_num, row in _read_csv_rows(path, REQUIRED_DRIVER_COLUMNS):
        driver_id = row.get("driver_id", "").strip()
        try:
            if not driver_id:
                raise ValueError("Missing driver_id")
            if driver_id in seen_ids:
                raise ValueError(f"Duplicate driver_id '{driver_id}'")
            name = row.get("name", "").strip()
            if not name:
                raise ValueError("Missing driver name")
            licence_class = row.get("licence_class", "").upper()
            if licence_class not in VALID_LICENCE_CLASSES:
                raise ValueError(f"Unknown licence_class '{licence_class}'")
            hazmat_certified = _parse_bool(row["hazmat_certified"], "hazmat_certified")
            depot = row.get("depot", "").upper()
            if depot not in DEPOTS:
                raise ValueError(f"Unknown depot '{depot}'")
            hours = _parse_finite_float(row["hours_driven_today"], "hours_driven_today")
            if hours < 0.0 or hours > 24.0:
                raise ValueError(f"hours_driven_today out of [0, 24]: {hours}")
            on_duty = _parse_bool(row["on_duty"], "on_duty")
            rating = _parse_finite_float(row["rating"], "rating")
            if rating < 1.0 or rating > 5.0:
                raise ValueError(f"rating out of [1.0, 5.0]: {rating}")

            seen_ids.add(driver_id)
            drivers.append(
                DriverRow(
                    driver_id=driver_id,
                    name=name,
                    licence_class=licence_class,
                    hazmat_certified=hazmat_certified,
                    depot=depot,
                    hours_driven_today=hours,
                    on_duty=on_duty,
                    rating=rating,
                )
            )
            if not on_duty:
                issues.append(
                    AuditIssue(
                        source_file=path.name,
                        row_number=row_num,
                        record_id=driver_id,
                        severity="warning",
                        reason="Driver is off duty (on_duty=false); ineligible until on duty.",
                    )
                )
            elif hours >= MAX_DAILY_HOURS - 0.5:
                issues.append(
                    AuditIssue(
                        source_file=path.name,
                        row_number=row_num,
                        record_id=driver_id,
                        severity="warning",
                        reason=(
                            f"Driver already has {hours}h driven today; cannot take any "
                            f"non-zero distance trip within the {MAX_DAILY_HOURS}h daily limit "
                            f"after 0.5h handling."
                        ),
                    )
                )
        except ValueError as exc:
            rejected += 1
            issues.append(
                AuditIssue(
                    source_file=path.name,
                    row_number=row_num,
                    record_id=driver_id or None,
                    severity="rejected",
                    reason=str(exc),
                )
            )

    return drivers, issues, rejected


def load_trucks_csv(path: Path) -> tuple[list[TruckRow], list[AuditIssue], int]:
    """Load and validate trucks.csv, quarantining malformed or duplicate rows."""
    issues: list[AuditIssue] = []
    trucks: list[TruckRow] = []
    seen_ids: set[str] = set()
    rejected = 0

    for row_num, row in _read_csv_rows(path, REQUIRED_TRUCK_COLUMNS):
        truck_id = row.get("truck_id", "").strip()
        try:
            if not truck_id:
                raise ValueError("Missing truck_id")
            if truck_id in seen_ids:
                raise ValueError(f"Duplicate truck_id '{truck_id}'")
            truck_type = row.get("type", "").strip()
            if not truck_type:
                raise ValueError("Missing truck type")
            capacity_kg = _parse_finite_float(row["capacity_kg"], "capacity_kg")
            capacity_m3 = _parse_finite_float(row["capacity_m3"], "capacity_m3")
            gvw_kg = _parse_finite_float(row["gvw_kg"], "gvw_kg")
            if capacity_kg <= 0 or capacity_m3 <= 0 or gvw_kg <= 0:
                raise ValueError("capacity_kg, capacity_m3, and gvw_kg must be positive")
            refrigerated = _parse_bool(row["refrigerated"], "refrigerated")
            hazmat_approved = _parse_bool(row["hazmat_approved"], "hazmat_approved")
            depot = row.get("depot", "").upper()
            if depot not in DEPOTS:
                raise ValueError(f"Unknown depot '{depot}'")
            status = row.get("status", "").lower()
            if status not in VALID_TRUCK_STATUSES:
                raise ValueError(f"Invalid truck status '{status}'")

            seen_ids.add(truck_id)
            trucks.append(
                TruckRow(
                    truck_id=truck_id,
                    type=truck_type,
                    capacity_kg=capacity_kg,
                    capacity_m3=capacity_m3,
                    gvw_kg=gvw_kg,
                    refrigerated=refrigerated,
                    hazmat_approved=hazmat_approved,
                    depot=depot,
                    status=status,
                )
            )
            if status == "maintenance":
                issues.append(
                    AuditIssue(
                        source_file=path.name,
                        row_number=row_num,
                        record_id=truck_id,
                        severity="warning",
                        reason="Truck status is 'maintenance'; excluded from routing.",
                    )
                )
        except ValueError as exc:
            rejected += 1
            issues.append(
                AuditIssue(
                    source_file=path.name,
                    row_number=row_num,
                    record_id=truck_id or None,
                    severity="rejected",
                    reason=str(exc),
                )
            )

    return trucks, issues, rejected


def load_orders_csv(path: Path) -> tuple[list[OrderRequest], list[AuditIssue], int]:
    """Load and validate orders.csv, rejecting duplicate order IDs and invalid rows."""
    issues: list[AuditIssue] = []
    orders: list[OrderRequest] = []
    seen_ids: set[str] = set()
    rejected = 0

    for row_num, row in _read_csv_rows(path, REQUIRED_ORDER_COLUMNS):
        order_id = row.get("order_id", "").strip()
        try:
            if not order_id:
                raise ValueError("Missing order_id")
            if order_id in seen_ids:
                raise ValueError(f"Duplicate order_id '{order_id}' (keeping first row)")
            priority = row.get("priority", "").lower()
            if priority not in VALID_PRIORITIES:
                raise ValueError(f"Unknown priority '{priority}'")

            order = OrderRequest(
                order_id=order_id,
                customer=row.get("customer", ""),
                pickup_lat=_parse_finite_float(row["pickup_lat"], "pickup_lat"),
                pickup_lon=_parse_finite_float(row["pickup_lon"], "pickup_lon"),
                drop_lat=_parse_finite_float(row["drop_lat"], "drop_lat"),
                drop_lon=_parse_finite_float(row["drop_lon"], "drop_lon"),
                weight_kg=_parse_finite_float(row["weight_kg"], "weight_kg"),
                volume_m3=_parse_finite_float(row["volume_m3"], "volume_m3"),
                temp_controlled=_parse_bool(row["temp_controlled"], "temp_controlled"),
                hazmat=_parse_bool(row["hazmat"], "hazmat"),
                priority=priority,  # type: ignore[arg-type]
            )
            seen_ids.add(order_id)
            orders.append(order)
        except Exception as exc:
            rejected += 1
            issues.append(
                AuditIssue(
                    source_file=path.name,
                    row_number=row_num,
                    record_id=order_id or None,
                    severity="rejected",
                    reason=str(exc),
                )
            )

    return orders, issues, rejected


def load_dataset(data_dir: Path) -> LoadedDataset:
    """Load and audit drivers.csv, trucks.csv, and orders.csv (if present)."""
    drivers, d_issues, d_rej = load_drivers_csv(data_dir / "drivers.csv")
    trucks, t_issues, t_rej = load_trucks_csv(data_dir / "trucks.csv")

    orders: list[OrderRequest] = []
    o_issues: list[AuditIssue] = []
    o_rej = 0
    orders_path = data_dir / "orders.csv"
    if orders_path.exists():
        orders, o_issues, o_rej = load_orders_csv(orders_path)

    return LoadedDataset(
        drivers=drivers,
        trucks=trucks,
        orders=orders,
        issues=[*d_issues, *t_issues, *o_issues],
        drivers_rejected=d_rej,
        trucks_rejected=t_rej,
        orders_rejected=o_rej,
    )
