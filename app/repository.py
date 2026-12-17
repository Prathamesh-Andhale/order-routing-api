"""SQLite-backed state repository with transactional concurrency control and idempotency."""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

from app.data_loader import load_dataset
from app.models import (
    AssignmentRecord,
    BatchOrderItemResult,
    BatchRouteResponse,
    CancelAssignmentResponse,
    CompleteAssignmentResponse,
    DataAuditSummary,
    DistanceBreakdown,
    DriverSnapshot,
    OrderRequest,
    ScoreBreakdown,
    TruckSnapshot,
    UnroutableResponse,
)
from app.routing import CandidateMatch, select_best_pair, sort_batch_orders


class AssignmentNotFoundError(Exception):
    """Raised when an assignment ID does not exist."""


class OrderConflictError(Exception):
    """Raised when an existing order_id is retried with a different payload."""


class AssignmentStateError(Exception):
    """Raised when an invalid state transition is requested (e.g. cancelling completed order)."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


class RoutingRepository:
    """Thread-safe, restart-persistent SQLite store for fleet and order assignments."""

    def __init__(self, data_dir: Path, db_path: Path) -> None:
        self.data_dir = data_dir
        self.db_path = db_path
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self._audit_summary: DataAuditSummary | None = None

    def initialize(self) -> None:
        """Open SQLite DB, apply schema, audit CSVs, and seed initial fleet if empty."""
        with self._lock:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(
                str(self.db_path),
                timeout=30.0,
                isolation_level=None,
                check_same_thread=False,
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            self._conn = conn

            self._create_schema(conn)
            loaded = load_dataset(self.data_dir)
            self._audit_summary = DataAuditSummary(
                drivers_loaded=len(loaded.drivers),
                drivers_rejected=loaded.drivers_rejected,
                trucks_loaded=len(loaded.trucks),
                trucks_rejected=loaded.trucks_rejected,
                orders_valid=len(loaded.orders),
                orders_rejected=loaded.orders_rejected,
                issues=loaded.issues,
            )

            driver_count = conn.execute("SELECT COUNT(*) FROM drivers").fetchone()[0]
            truck_count = conn.execute("SELECT COUNT(*) FROM trucks").fetchone()[0]
            if driver_count == 0 and truck_count == 0:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    conn.executemany(
                        """
                        INSERT INTO drivers (
                            driver_id, name, licence_class, hazmat_certified,
                            depot, hours_driven_today, on_duty, rating
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        [
                            (
                                d.driver_id,
                                d.name,
                                d.licence_class,
                                int(d.hazmat_certified),
                                d.depot,
                                d.hours_driven_today,
                                int(d.on_duty),
                                d.rating,
                            )
                            for d in loaded.drivers
                        ],
                    )
                    conn.executemany(
                        """
                        INSERT INTO trucks (
                            truck_id, type, capacity_kg, capacity_m3, gvw_kg,
                            refrigerated, hazmat_approved, depot, status
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        [
                            (
                                t.truck_id,
                                t.type,
                                t.capacity_kg,
                                t.capacity_m3,
                                t.gvw_kg,
                                int(t.refrigerated),
                                int(t.hazmat_approved),
                                t.depot,
                                t.status,
                            )
                            for t in loaded.trucks
                        ],
                    )
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise

    def close(self) -> None:
        """Close the SQLite connection."""
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def _require_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("Repository has not been initialized.")
        return self._conn

    @staticmethod
    def _create_schema(conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS drivers (
                driver_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                licence_class TEXT NOT NULL,
                hazmat_certified INTEGER NOT NULL,
                depot TEXT NOT NULL,
                hours_driven_today REAL NOT NULL,
                on_duty INTEGER NOT NULL,
                rating REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS trucks (
                truck_id TEXT PRIMARY KEY,
                type TEXT NOT NULL,
                capacity_kg REAL NOT NULL,
                capacity_m3 REAL NOT NULL,
                gvw_kg REAL NOT NULL,
                refrigerated INTEGER NOT NULL,
                hazmat_approved INTEGER NOT NULL,
                depot TEXT NOT NULL,
                status TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS assignments (
                order_id TEXT PRIMARY KEY,
                order_payload_json TEXT NOT NULL,
                customer TEXT NOT NULL,
                priority TEXT NOT NULL,
                status TEXT NOT NULL,
                depot TEXT NOT NULL,
                driver_id TEXT NOT NULL REFERENCES drivers(driver_id),
                truck_id TEXT NOT NULL REFERENCES trucks(truck_id),
                driver_snapshot_json TEXT NOT NULL,
                truck_snapshot_json TEXT NOT NULL,
                depot_to_pickup_km REAL NOT NULL,
                pickup_to_drop_km REAL NOT NULL,
                total_km REAL NOT NULL,
                estimated_hours REAL NOT NULL,
                score REAL NOT NULL,
                score_breakdown_json TEXT NOT NULL,
                reason TEXT NOT NULL,
                created_at TEXT NOT NULL,
                completed_at TEXT,
                cancelled_at TEXT
            );

            CREATE UNIQUE INDEX IF NOT EXISTS idx_open_driver
                ON assignments(driver_id) WHERE status = 'assigned';

            CREATE UNIQUE INDEX IF NOT EXISTS idx_open_truck
                ON assignments(truck_id) WHERE status = 'assigned';
            """
        )

    def get_audit_summary(self) -> DataAuditSummary:
        if self._audit_summary is None:
            raise RuntimeError("Repository has not been initialized.")
        return self._audit_summary

    def list_drivers(
        self, available_only: bool = False, depot: str | None = None
    ) -> list[DriverSnapshot]:
        with self._lock:
            conn = self._require_conn()
            drivers = self._fetch_drivers(conn)
            if depot is not None:
                depot_upper = depot.upper()
                drivers = [d for d in drivers if d.depot == depot_upper]
            if available_only:
                drivers = [d for d in drivers if d.available]
            return drivers

    def list_trucks(
        self, available_only: bool = False, depot: str | None = None
    ) -> list[TruckSnapshot]:
        with self._lock:
            conn = self._require_conn()
            trucks = self._fetch_trucks(conn)
            if depot is not None:
                depot_upper = depot.upper()
                trucks = [t for t in trucks if t.depot == depot_upper]
            if available_only:
                trucks = [t for t in trucks if t.available]
            return trucks

    def get_fleet_counts(self) -> dict[str, int]:
        with self._lock:
            conn = self._require_conn()
            drivers = self._fetch_drivers(conn)
            trucks = self._fetch_trucks(conn)
            open_assignments = conn.execute(
                "SELECT COUNT(*) FROM assignments WHERE status = 'assigned'"
            ).fetchone()[0]
            return {
                "drivers_total": len(drivers),
                "drivers_available": sum(1 for d in drivers if d.available),
                "trucks_total": len(trucks),
                "trucks_available": sum(1 for t in trucks if t.available),
                "open_assignments": open_assignments,
            }

    def list_assignments(self, status: str | None = None) -> list[AssignmentRecord]:
        with self._lock:
            conn = self._require_conn()
            if status is not None:
                rows = conn.execute(
                    "SELECT * FROM assignments WHERE status = ? ORDER BY created_at, order_id",
                    (status,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM assignments ORDER BY created_at, order_id"
                ).fetchall()
            return [self._row_to_assignment(r) for r in rows]

    def get_assignment(self, order_id: str) -> AssignmentRecord:
        with self._lock:
            conn = self._require_conn()
            row = conn.execute(
                "SELECT * FROM assignments WHERE order_id = ?", (order_id,)
            ).fetchone()
            if row is None:
                raise AssignmentNotFoundError(f"Assignment '{order_id}' not found.")
            return self._row_to_assignment(row)

    def route_order(self, order: OrderRequest) -> AssignmentRecord | UnroutableResponse:
        """Route a single order atomically with idempotent retry support."""
        with self._lock:
            conn = self._require_conn()
            conn.execute("BEGIN IMMEDIATE")
            try:
                result = self._route_order_in_tx(conn, order)
                conn.execute("COMMIT")
                return result
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def route_batch(self, orders: list[OrderRequest]) -> BatchRouteResponse:
        """Route a batch of orders in priority/scarcity order inside one atomic transaction."""
        with self._lock:
            conn = self._require_conn()
            ordered_items = sort_batch_orders(orders)
            processing_order = [item.order_id for _, item in ordered_items]
            results_by_index: dict[int, BatchOrderItemResult] = {}

            conn.execute("BEGIN IMMEDIATE")
            try:
                for rank, (orig_idx, order) in enumerate(ordered_items, start=1):
                    try:
                        outcome = self._route_order_in_tx(conn, order)
                        if isinstance(outcome, AssignmentRecord):
                            results_by_index[orig_idx] = BatchOrderItemResult(
                                order_id=order.order_id,
                                processing_rank=rank,
                                status=outcome.status,  # "assigned" or "completed"
                                routed=True,
                                idempotent_replay=outcome.idempotent_replay,
                                assignment=outcome,
                            )
                        else:
                            results_by_index[orig_idx] = BatchOrderItemResult(
                                order_id=order.order_id,
                                processing_rank=rank,
                                status="unroutable",
                                routed=False,
                                unroutable=outcome,
                            )
                    except OrderConflictError as exc:
                        results_by_index[orig_idx] = BatchOrderItemResult(
                            order_id=order.order_id,
                            processing_rank=rank,
                            status="conflict",
                            routed=False,
                            error=str(exc),
                        )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

            ordered_results = [results_by_index[i] for i in range(len(orders))]
            assigned_count = sum(1 for r in ordered_results if r.routed)
            unroutable_count = sum(
                1 for r in ordered_results if r.status == "unroutable"
            )
            conflict_count = sum(1 for r in ordered_results if r.status == "conflict")

            return BatchRouteResponse(
                total_orders=len(orders),
                assigned_count=assigned_count,
                unroutable_count=unroutable_count,
                conflict_count=conflict_count,
                processing_order=processing_order,
                ordering_rationale=(
                    "Orders are dispatched with express priority first, then specialized "
                    "requirements (temp_controlled + hazmat), then largest capacity footprint, "
                    "preserving scarce equipment and drivers for constrained loads."
                ),
                results=ordered_results,
            )

    def cancel_assignment(self, order_id: str) -> CancelAssignmentResponse:
        """Cancel an open assignment, freeing both the driver and the truck."""
        with self._lock:
            conn = self._require_conn()
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT * FROM assignments WHERE order_id = ?", (order_id,)
                ).fetchone()
                if row is None:
                    raise AssignmentNotFoundError(f"Assignment '{order_id}' not found.")

                status = row["status"]
                if status == "completed":
                    raise AssignmentStateError(
                        f"Assignment '{order_id}' is already completed and cannot be cancelled."
                    )
                if status == "cancelled":
                    conn.execute("COMMIT")
                    return CancelAssignmentResponse(
                        order_id=order_id,
                        status="cancelled",
                        freed_driver_id=row["driver_id"],
                        freed_truck_id=row["truck_id"],
                        already_cancelled=True,
                        message=f"Assignment '{order_id}' was already cancelled.",
                    )

                now = _utc_now_iso()
                conn.execute(
                    "UPDATE assignments SET status = 'cancelled', cancelled_at = ? WHERE order_id = ?",
                    (now, order_id),
                )
                conn.execute("COMMIT")
                return CancelAssignmentResponse(
                    order_id=order_id,
                    status="cancelled",
                    freed_driver_id=row["driver_id"],
                    freed_truck_id=row["truck_id"],
                    already_cancelled=False,
                    message=(
                        f"Cancelled assignment '{order_id}'; freed driver "
                        f"{row['driver_id']} and truck {row['truck_id']}."
                    ),
                )
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def complete_assignment(self, order_id: str) -> CompleteAssignmentResponse:
        """Mark an assignment completed, freeing the truck and driver and crediting trip hours."""
        with self._lock:
            conn = self._require_conn()
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT * FROM assignments WHERE order_id = ?", (order_id,)
                ).fetchone()
                if row is None:
                    raise AssignmentNotFoundError(f"Assignment '{order_id}' not found.")

                status = row["status"]
                if status == "cancelled":
                    raise AssignmentStateError(
                        f"Assignment '{order_id}' is cancelled and cannot be completed."
                    )

                driver_id = row["driver_id"]
                truck_id = row["truck_id"]

                if status == "completed":
                    driver_row = conn.execute(
                        "SELECT hours_driven_today FROM drivers WHERE driver_id = ?",
                        (driver_id,),
                    ).fetchone()
                    conn.execute("COMMIT")
                    return CompleteAssignmentResponse(
                        order_id=order_id,
                        status="completed",
                        freed_truck_id=truck_id,
                        driver_id=driver_id,
                        hours_added=0.0,
                        driver_hours_driven_today=round(
                            float(driver_row["hours_driven_today"]), 2
                        ),
                        already_completed=True,
                        message=(
                            f"Assignment '{order_id}' was already marked completed; "
                            f"no additional hours added."
                        ),
                    )

                est_hours = float(row["estimated_hours"])
                now = _utc_now_iso()
                conn.execute(
                    """
                    UPDATE drivers
                    SET hours_driven_today = ROUND(hours_driven_today + ?, 4)
                    WHERE driver_id = ?
                    """,
                    (est_hours, driver_id),
                )
                conn.execute(
                    "UPDATE assignments SET status = 'completed', completed_at = ? WHERE order_id = ?",
                    (now, order_id),
                )
                driver_row = conn.execute(
                    "SELECT hours_driven_today FROM drivers WHERE driver_id = ?",
                    (driver_id,),
                ).fetchone()
                conn.execute("COMMIT")

                new_hours = round(float(driver_row["hours_driven_today"]), 2)
                return CompleteAssignmentResponse(
                    order_id=order_id,
                    status="completed",
                    freed_truck_id=truck_id,
                    driver_id=driver_id,
                    hours_added=round(est_hours, 2),
                    driver_hours_driven_today=new_hours,
                    already_completed=False,
                    message=(
                        f"Completed assignment '{order_id}'; freed truck {truck_id} and driver "
                        f"{driver_id} (+{est_hours:.2f}h, total today {new_hours:.2f}h)."
                    ),
                )
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def _route_order_in_tx(
        self, conn: sqlite3.Connection, order: OrderRequest
    ) -> AssignmentRecord | UnroutableResponse:
        payload_json = json.dumps(order.canonical_dict(), sort_keys=True)
        existing = conn.execute(
            "SELECT * FROM assignments WHERE order_id = ?", (order.order_id,)
        ).fetchone()

        if existing is not None:
            if existing["status"] in {"assigned", "completed"}:
                if existing["order_payload_json"] == payload_json:
                    return self._row_to_assignment(existing, idempotent_replay=True)
                raise OrderConflictError(
                    f"Order '{order.order_id}' already exists with status "
                    f"'{existing['status']}' and different order details."
                )

        drivers = self._fetch_drivers(conn)
        trucks = self._fetch_trucks(conn)
        outcome = select_best_pair(order, drivers, trucks)

        if not isinstance(outcome, CandidateMatch):
            return UnroutableResponse(
                order_id=order.order_id,
                customer=order.customer,
                priority=order.priority,
                reason=outcome.reason,
                blocking_rules=outcome.blocking_rules,
                depot_diagnostics=outcome.depot_diagnostics,
            )

        assigned_driver = outcome.driver.model_copy(
            update={"assigned_order_id": order.order_id, "available": False}
        )
        assigned_truck = outcome.truck.model_copy(
            update={"assigned_order_id": order.order_id, "available": False}
        )
        created_at = _utc_now_iso()

        # Replace any previously cancelled row for the same order_id or insert fresh.
        conn.execute(
            """
            INSERT INTO assignments (
                order_id, order_payload_json, customer, priority, status,
                depot, driver_id, truck_id,
                driver_snapshot_json, truck_snapshot_json,
                depot_to_pickup_km, pickup_to_drop_km, total_km,
                estimated_hours, score, score_breakdown_json, reason,
                created_at, completed_at, cancelled_at
            ) VALUES (?, ?, ?, ?, 'assigned', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL)
            ON CONFLICT(order_id) DO UPDATE SET
                order_payload_json = excluded.order_payload_json,
                customer = excluded.customer,
                priority = excluded.priority,
                status = 'assigned',
                depot = excluded.depot,
                driver_id = excluded.driver_id,
                truck_id = excluded.truck_id,
                driver_snapshot_json = excluded.driver_snapshot_json,
                truck_snapshot_json = excluded.truck_snapshot_json,
                depot_to_pickup_km = excluded.depot_to_pickup_km,
                pickup_to_drop_km = excluded.pickup_to_drop_km,
                total_km = excluded.total_km,
                estimated_hours = excluded.estimated_hours,
                score = excluded.score,
                score_breakdown_json = excluded.score_breakdown_json,
                reason = excluded.reason,
                created_at = excluded.created_at,
                completed_at = NULL,
                cancelled_at = NULL
            """,
            (
                order.order_id,
                payload_json,
                order.customer,
                order.priority,
                outcome.depot,
                assigned_driver.driver_id,
                assigned_truck.truck_id,
                assigned_driver.model_dump_json(),
                assigned_truck.model_dump_json(),
                outcome.distance.depot_to_pickup_km,
                outcome.distance.pickup_to_drop_km,
                outcome.distance.total_km,
                outcome.estimated_hours,
                outcome.score_breakdown.total_score,
                outcome.score_breakdown.model_dump_json(),
                outcome.reason,
                created_at,
            ),
        )

        return AssignmentRecord(
            order_id=order.order_id,
            customer=order.customer,
            priority=order.priority,
            status="assigned",
            routed=True,
            idempotent_replay=False,
            depot=outcome.depot,
            driver=assigned_driver,
            truck=assigned_truck,
            distance_km=outcome.distance,
            estimated_hours=outcome.estimated_hours,
            score=outcome.score_breakdown.total_score,
            score_breakdown=outcome.score_breakdown,
            reason=outcome.reason,
            created_at=created_at,
        )

    @staticmethod
    def _fetch_drivers(conn: sqlite3.Connection) -> list[DriverSnapshot]:
        rows = conn.execute(
            """
            SELECT
                d.*,
                a.order_id AS assigned_order_id
            FROM drivers d
            LEFT JOIN assignments a
                ON a.driver_id = d.driver_id AND a.status = 'assigned'
            ORDER BY d.driver_id
            """
        ).fetchall()
        result: list[DriverSnapshot] = []
        for r in rows:
            on_duty = bool(r["on_duty"])
            assigned_order_id = r["assigned_order_id"]
            hours = float(r["hours_driven_today"])
            result.append(
                DriverSnapshot(
                    driver_id=r["driver_id"],
                    name=r["name"],
                    licence_class=r["licence_class"],
                    hazmat_certified=bool(r["hazmat_certified"]),
                    depot=r["depot"],
                    hours_driven_today=round(hours, 2),
                    remaining_hours=round(max(0.0, 9.0 - hours), 2),
                    on_duty=on_duty,
                    rating=float(r["rating"]),
                    assigned_order_id=assigned_order_id,
                    available=on_duty and assigned_order_id is None,
                )
            )
        return result

    @staticmethod
    def _fetch_trucks(conn: sqlite3.Connection) -> list[TruckSnapshot]:
        rows = conn.execute(
            """
            SELECT
                t.*,
                a.order_id AS assigned_order_id
            FROM trucks t
            LEFT JOIN assignments a
                ON a.truck_id = t.truck_id AND a.status = 'assigned'
            ORDER BY t.truck_id
            """
        ).fetchall()
        result: list[TruckSnapshot] = []
        for r in rows:
            assigned_order_id = r["assigned_order_id"]
            result.append(
                TruckSnapshot(
                    truck_id=r["truck_id"],
                    type=r["type"],
                    capacity_kg=float(r["capacity_kg"]),
                    capacity_m3=float(r["capacity_m3"]),
                    gvw_kg=float(r["gvw_kg"]),
                    refrigerated=bool(r["refrigerated"]),
                    hazmat_approved=bool(r["hazmat_approved"]),
                    depot=r["depot"],
                    status=r["status"],
                    assigned_order_id=assigned_order_id,
                    available=(r["status"] == "available") and (assigned_order_id is None),
                )
            )
        return result

    @staticmethod
    def _row_to_assignment(
        row: sqlite3.Row, idempotent_replay: bool = False
    ) -> AssignmentRecord:
        return AssignmentRecord(
            order_id=row["order_id"],
            customer=row["customer"],
            priority=row["priority"],
            status=row["status"],
            routed=True,
            idempotent_replay=idempotent_replay,
            depot=row["depot"],
            driver=DriverSnapshot.model_validate_json(row["driver_snapshot_json"]),
            truck=TruckSnapshot.model_validate_json(row["truck_snapshot_json"]),
            distance_km=DistanceBreakdown(
                depot_to_pickup_km=float(row["depot_to_pickup_km"]),
                pickup_to_drop_km=float(row["pickup_to_drop_km"]),
                total_km=float(row["total_km"]),
            ),
            estimated_hours=float(row["estimated_hours"]),
            score=float(row["score"]),
            score_breakdown=ScoreBreakdown.model_validate_json(
                row["score_breakdown_json"]
            ),
            reason=row["reason"],
            created_at=row["created_at"],
            completed_at=row["completed_at"],
            cancelled_at=row["cancelled_at"],
        )
