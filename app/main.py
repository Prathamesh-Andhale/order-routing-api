"""FastAPI application and HTTP endpoints for the Order Routing API."""
from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Literal, Union

from fastapi import Body, FastAPI, HTTPException, Query, Request, status

from app.config import DEPOTS, Settings
from app.models import (
    AssignmentRecord,
    BatchRouteRequest,
    BatchRouteResponse,
    CancelAssignmentResponse,
    CompleteAssignmentResponse,
    DataAuditSummary,
    DriverSnapshot,
    OrderRequest,
    TruckSnapshot,
    UnroutableResponse,
)
from app.repository import (
    AssignmentNotFoundError,
    AssignmentStateError,
    OrderConflictError,
    RoutingRepository,
)


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create and configure a FastAPI application instance."""
    resolved_settings = settings or Settings.from_env()
    repo = RoutingRepository(
        data_dir=resolved_settings.data_dir,
        db_path=resolved_settings.db_path,
    )

    @asynccontextmanager
    async def lifespan(app_instance: FastAPI):
        repo.initialize()
        app_instance.state.repo = repo
        try:
            yield
        finally:
            repo.close()

    app = FastAPI(
        title="Order Routing API",
        version="1.0.0",
        description=(
            "Logistics dispatch service that routes delivery orders to the optimal "
            "valid (driver, truck) pair across regional depots."
        ),
        lifespan=lifespan,
    )

    def _get_repo(request: Request) -> RoutingRepository:
        return request.app.state.repo

    @app.get("/health", tags=["Health"])
    def health(request: Request) -> dict:
        """Return service health status, fleet availability counts, and CSV audit summary."""
        repository = _get_repo(request)
        audit = repository.get_audit_summary()
        return {
            "status": "ok",
            "service": "order-routing-api",
            "fleet": repository.get_fleet_counts(),
            "csv_audit": {
                "drivers_loaded": audit.drivers_loaded,
                "drivers_rejected": audit.drivers_rejected,
                "trucks_loaded": audit.trucks_loaded,
                "trucks_rejected": audit.trucks_rejected,
                "orders_valid": audit.orders_valid,
                "orders_rejected": audit.orders_rejected,
                "issues_count": len(audit.issues),
            },
        }

    @app.get("/fleet/audit", response_model=DataAuditSummary, tags=["Fleet"])
    def fleet_audit(request: Request) -> DataAuditSummary:
        """Inspect issues and warnings discovered during startup CSV ingestion."""
        return _get_repo(request).get_audit_summary()

    @app.get("/drivers", response_model=list[DriverSnapshot], tags=["Fleet"])
    def list_drivers(
        request: Request,
        available_only: bool = Query(
            default=False,
            description="When true, return only on-duty drivers not assigned to an open order.",
        ),
        depot: str | None = Query(
            default=None,
            description="Optional depot filter (DEL, BOM, BLR, HYD).",
        ),
    ) -> list[DriverSnapshot]:
        """List drivers and their current shift/assignment state."""
        normalized_depot = _validate_depot_filter(depot)
        return _get_repo(request).list_drivers(
            available_only=available_only, depot=normalized_depot
        )

    @app.get("/trucks", response_model=list[TruckSnapshot], tags=["Fleet"])
    def list_trucks(
        request: Request,
        available_only: bool = Query(
            default=False,
            description="When true, return only available trucks not assigned to an open order.",
        ),
        depot: str | None = Query(
            default=None,
            description="Optional depot filter (DEL, BOM, BLR, HYD).",
        ),
    ) -> list[TruckSnapshot]:
        """List trucks and their current maintenance/assignment state."""
        normalized_depot = _validate_depot_filter(depot)
        return _get_repo(request).list_trucks(
            available_only=available_only, depot=normalized_depot
        )

    @app.post(
        "/orders/route",
        response_model=Union[AssignmentRecord, UnroutableResponse],
        tags=["Routing"],
    )
    def route_order(
        request: Request, order: OrderRequest
    ) -> Union[AssignmentRecord, UnroutableResponse]:
        """Route a single order to the best valid (driver, truck) pair or explain blocking rules."""
        try:
            return _get_repo(request).route_order(order)
        except OrderConflictError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=str(exc),
            ) from exc

    @app.post(
        "/orders/route-batch",
        response_model=BatchRouteResponse,
        tags=["Routing"],
    )
    def route_batch(
        request: Request,
        payload: Union[BatchRouteRequest, list[OrderRequest]] = Body(...),
    ) -> BatchRouteResponse:
        """Route multiple orders in one atomic batch, prioritizing express and constrained loads."""
        orders = payload.orders if isinstance(payload, BatchRouteRequest) else payload
        if not orders:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Batch must contain at least one order.",
            )
        if len(orders) > 500:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Batch cannot exceed 500 orders.",
            )
        return _get_repo(request).route_batch(orders)

    @app.get("/assignments", response_model=list[AssignmentRecord], tags=["Assignments"])
    def list_assignments(
        request: Request,
        assignment_status: Literal["assigned", "completed", "cancelled"] | None = Query(
            default=None,
            alias="status",
            description="Optional status filter: assigned, completed, or cancelled.",
        ),
    ) -> list[AssignmentRecord]:
        """List recorded order assignments."""
        return _get_repo(request).list_assignments(status=assignment_status)

    @app.get(
        "/assignments/{order_id}",
        response_model=AssignmentRecord,
        tags=["Assignments"],
    )
    def get_assignment(request: Request, order_id: str) -> AssignmentRecord:
        """Fetch an assignment by order_id."""
        try:
            return _get_repo(request).get_assignment(order_id)
        except AssignmentNotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
            ) from exc

    @app.delete(
        "/assignments/{order_id}",
        response_model=CancelAssignmentResponse,
        tags=["Assignments"],
    )
    def cancel_assignment(request: Request, order_id: str) -> CancelAssignmentResponse:
        """Cancel an open assignment and release both driver and truck."""
        try:
            return _get_repo(request).cancel_assignment(order_id)
        except AssignmentNotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
            ) from exc
        except AssignmentStateError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail=str(exc)
            ) from exc

    @app.post(
        "/assignments/{order_id}/complete",
        response_model=CompleteAssignmentResponse,
        tags=["Assignments"],
    )
    def complete_assignment(request: Request, order_id: str) -> CompleteAssignmentResponse:
        """Mark an open assignment completed, release resources, and add trip hours to driver."""
        try:
            return _get_repo(request).complete_assignment(order_id)
        except AssignmentNotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
            ) from exc
        except AssignmentStateError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail=str(exc)
            ) from exc

    return app


def _validate_depot_filter(depot: str | None) -> str | None:
    if depot is None:
        return None
    upper = depot.strip().upper()
    if upper not in DEPOTS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Unknown depot '{depot}'. Must be one of {sorted(DEPOTS)}.",
        )
    return upper


app = create_app()
