"""Pydantic models and domain schemas for the Order Routing API."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator


class OrderRequest(BaseModel):
    """Incoming delivery order payload."""

    model_config = ConfigDict(extra="forbid")

    order_id: str = Field(..., min_length=1, max_length=64)
    customer: str = Field(..., min_length=1, max_length=128)
    pickup_lat: float = Field(..., ge=-90.0, le=90.0, allow_inf_nan=False)
    pickup_lon: float = Field(..., ge=-180.0, le=180.0, allow_inf_nan=False)
    drop_lat: float = Field(..., ge=-90.0, le=90.0, allow_inf_nan=False)
    drop_lon: float = Field(..., ge=-180.0, le=180.0, allow_inf_nan=False)
    weight_kg: float = Field(..., gt=0.0, allow_inf_nan=False)
    volume_m3: float = Field(..., gt=0.0, allow_inf_nan=False)
    temp_controlled: StrictBool
    hazmat: StrictBool
    priority: Literal["express", "standard"]

    @field_validator("order_id", "customer")
    @classmethod
    def strip_non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Field must not be blank or whitespace only.")
        return cleaned

    def canonical_dict(self) -> dict:
        """Canonical representation used for idempotency payload comparison."""
        return {
            "order_id": self.order_id,
            "customer": self.customer,
            "pickup_lat": round(float(self.pickup_lat), 6),
            "pickup_lon": round(float(self.pickup_lon), 6),
            "drop_lat": round(float(self.drop_lat), 6),
            "drop_lon": round(float(self.drop_lon), 6),
            "weight_kg": round(float(self.weight_kg), 4),
            "volume_m3": round(float(self.volume_m3), 4),
            "temp_controlled": bool(self.temp_controlled),
            "hazmat": bool(self.hazmat),
            "priority": self.priority,
        }


class BatchRouteRequest(BaseModel):
    """Wrapper payload for routing a batch of orders."""

    model_config = ConfigDict(extra="forbid")

    orders: list[OrderRequest] = Field(..., min_length=1, max_length=500)


class DriverSnapshot(BaseModel):
    """Current driver state exposed by the API."""

    driver_id: str
    name: str
    licence_class: Literal["LMV", "HMV"]
    hazmat_certified: bool
    depot: str
    hours_driven_today: float
    remaining_hours: float
    on_duty: bool
    rating: float
    assigned_order_id: str | None = None
    available: bool


class TruckSnapshot(BaseModel):
    """Current truck state exposed by the API."""

    truck_id: str
    type: str
    capacity_kg: float
    capacity_m3: float
    gvw_kg: float
    refrigerated: bool
    hazmat_approved: bool
    depot: str
    status: str
    assigned_order_id: str | None = None
    available: bool


class DistanceBreakdown(BaseModel):
    """Distance details in kilometres."""

    depot_to_pickup_km: float
    pickup_to_drop_km: float
    total_km: float


class ScoreBreakdown(BaseModel):
    """Transparent scoring breakdown for a chosen driver + truck pair."""

    capacity_fit_score: float
    driver_quality_score: float
    shift_headroom_score: float
    depot_proximity_score: float
    capability_preservation_penalty: float
    total_score: float


class BlockingRuleDetail(BaseModel):
    """Describes a specific routing rule that blocked candidate pairs."""

    rule_id: str
    rule_name: str
    description: str
    affected_candidates: int


class DepotDiagnostic(BaseModel):
    """Per-depot feasibility summary when an order cannot be routed."""

    depot: str
    distance_to_pickup_km: float
    within_100km: bool
    estimated_trip_hours: float | None = None
    eligible_trucks_count: int = 0
    eligible_drivers_count: int = 0
    valid_pairs_count: int = 0
    elimination_reasons: list[str] = Field(default_factory=list)


class AssignmentRecord(BaseModel):
    """Full assignment record returned by routing and assignment endpoints."""

    order_id: str
    customer: str
    priority: Literal["express", "standard"]
    status: Literal["assigned", "completed", "cancelled"]
    routed: bool = True
    idempotent_replay: bool = False
    depot: str
    driver: DriverSnapshot
    truck: TruckSnapshot
    distance_km: DistanceBreakdown
    estimated_hours: float
    score: float
    score_breakdown: ScoreBreakdown
    reason: str
    created_at: str
    completed_at: str | None = None
    cancelled_at: str | None = None


class UnroutableResponse(BaseModel):
    """Structured explanation returned when no valid driver + truck pair exists."""

    order_id: str
    customer: str
    priority: Literal["express", "standard"]
    status: Literal["unroutable"] = "unroutable"
    routed: bool = False
    reason: str
    blocking_rules: list[BlockingRuleDetail]
    depot_diagnostics: list[DepotDiagnostic]


class BatchOrderItemResult(BaseModel):
    """Result entry inside a batch routing response."""

    order_id: str
    processing_rank: int
    status: Literal["assigned", "completed", "unroutable", "conflict"]
    routed: bool
    idempotent_replay: bool = False
    assignment: AssignmentRecord | None = None
    unroutable: UnroutableResponse | None = None
    error: str | None = None


class BatchRouteResponse(BaseModel):
    """Summary and per-order results for batch routing."""

    total_orders: int
    assigned_count: int
    unroutable_count: int
    conflict_count: int
    processing_order: list[str]
    ordering_rationale: str
    results: list[BatchOrderItemResult]


class CancelAssignmentResponse(BaseModel):
    """Result of cancelling an assignment."""

    order_id: str
    status: Literal["cancelled"]
    freed_driver_id: str
    freed_truck_id: str
    already_cancelled: bool = False
    message: str


class CompleteAssignmentResponse(BaseModel):
    """Result of marking an assignment completed."""

    order_id: str
    status: Literal["completed"]
    freed_truck_id: str
    driver_id: str
    hours_added: float
    driver_hours_driven_today: float
    already_completed: bool = False
    message: str


class AuditIssue(BaseModel):
    """Data quality issue detected while reading input CSVs."""

    source_file: str
    row_number: int
    record_id: str | None = None
    severity: Literal["rejected", "warning"]
    reason: str


class DataAuditSummary(BaseModel):
    """Summary of CSV ingestion and sanitization checks."""

    drivers_loaded: int
    drivers_rejected: int
    trucks_loaded: int
    trucks_rejected: int
    orders_valid: int
    orders_rejected: int
    issues: list[AuditIssue]
