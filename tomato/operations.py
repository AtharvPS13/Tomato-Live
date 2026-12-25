"""Read-only, scope-isolated dispatch diagnostics for operators."""

import asyncio
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel
from sqlalchemy import text

from tomato.auth import Database, Role, TokenClaims, unauthorized
from tomato.errors import ErrorResponse

router = APIRouter(
    tags=["Operations"], responses={s: {"model": ErrorResponse} for s in (401, 403, 404, 429, 503)}
)
Scope = Literal["regular", "demo", "evaluation"]


class DispatchHealth(BaseModel):
    scope: Scope
    observed_at: datetime
    enabled_riders: int
    online_riders: int
    offline_riders: int
    disabled_riders: int
    total_slots: int
    online_slots: int
    occupied_slots: int
    available_online_slots: int
    pending_offers: int
    assigned_offers: int
    queued_jobs: int
    due_jobs: int
    supply_waiting_jobs: int
    quarantined_jobs: int
    oldest_queued_ready_seconds: float


# One MVCC snapshot. The live-offer uniqueness constraint prevents duplicate slots.
# Match jobs are counted only while their order is READY. No scan of delivered orders.
HEALTH = text("""
    WITH authorized AS (
        SELECT 1 FROM actors WHERE id=:actor AND role='admin'
            AND enabled AND NOT is_eval AND NOT is_demo
    ), scoped_riders AS MATERIALIZED (
        SELECT a.id, a.enabled,
            coalesce(l.received_at>statement_timestamp()-interval '60 seconds',false) AS fresh
        FROM actors a LEFT JOIN rider_locations l ON l.rider_id=a.id
        WHERE a.role='rider' AND a.is_eval=:evaluation AND a.is_demo=:demo
            AND EXISTS (SELECT FROM authorized)
    ), rider_totals AS (
        SELECT count(*) FILTER (WHERE enabled) AS enabled_riders,
            count(*) FILTER (WHERE enabled AND fresh) AS online_riders,
            count(*) FILTER (WHERE enabled AND NOT fresh) AS offline_riders,
            count(*) FILTER (WHERE NOT enabled) AS disabled_riders
        FROM scoped_riders
    ), slot_totals AS (
        SELECT count(*) AS total_slots,
            count(*) FILTER (WHERE r.enabled AND r.fresh) AS online_slots,
            count(f.id) AS occupied_slots,
            count(*) FILTER (
                WHERE r.enabled AND r.fresh AND f.id IS NULL
            ) AS available_online_slots,
            count(*) FILTER (WHERE f.state='PENDING') AS pending_offers,
            count(*) FILTER (WHERE f.state='ASSIGNED') AS assigned_offers
        FROM scoped_riders r JOIN rider_slots s ON s.rider_id=r.id
        LEFT JOIN offers f ON f.rider_id=s.rider_id AND f.slot_no=s.slot_no
            AND f.state IN ('PENDING','ASSIGNED')
    ), queue_totals AS (
        SELECT count(*) FILTER (WHERE j.failed_at IS NULL) AS queued_jobs,
            count(*) FILTER (
                WHERE j.failed_at IS NULL AND j.run_at<=statement_timestamp()
            ) AS due_jobs,
            count(*) FILTER (
                WHERE j.failed_at IS NULL AND j.wait_reason='NO_SUPPLY'
            ) AS supply_waiting_jobs,
            count(*) FILTER (WHERE j.failed_at IS NOT NULL) AS quarantined_jobs,
            coalesce(greatest(0,extract(epoch FROM statement_timestamp() -
                min(o.ready_at) FILTER (WHERE j.failed_at IS NULL))),0)::float8
                AS oldest_queued_ready_seconds
        FROM dispatch_jobs j JOIN orders o ON o.id=j.order_id
        JOIN actors a ON a.id=o.restaurant_id
        WHERE j.kind='match' AND o.status='READY'
            AND a.is_demo=:demo AND a.is_eval=:evaluation
            AND EXISTS (SELECT FROM authorized)
    )
    SELECT statement_timestamp() AS observed_at, r.*, s.*, q.*
    FROM authorized CROSS JOIN rider_totals r
    CROSS JOIN slot_totals s CROSS JOIN queue_totals q
""")


@router.get("/api/admin/dispatch-health")
async def dispatch_health(
    actor: TokenClaims,
    db: Database,
    request: Request,
    response: Response,
    scope: Scope = "regular",
) -> DispatchHealth:
    """Inspect live capacity and queued demand without exposing individual orders or GPS."""
    actor.require_role(Role.ADMIN)
    if (scope == "evaluation" and not request.app.state.enable_eval) or (
        scope == "demo" and not request.app.state.enable_demo_store
    ):
        raise HTTPException(404, "Scope unavailable")
    # Limit this optional read to one API database connection per process.
    lock: asyncio.Lock = request.app.state.operations_lock
    if lock.locked():
        raise HTTPException(
            429, "Dispatch snapshot already in progress", headers={"Retry-After": "1"}
        )
    try:
        async with lock, asyncio.timeout(2), db.begin() as conn:
            await conn.execute(text("SET TRANSACTION READ ONLY"))
            await conn.execute(text("SET LOCAL statement_timeout = '500ms'"))
            result = await conn.execute(
                HEALTH,
                {"actor": actor.id, "demo": scope == "demo", "evaluation": scope == "evaluation"},
            )
            row = result.mappings().one_or_none()
    except TimeoutError as exc:
        raise HTTPException(503, "Dispatch snapshot unavailable") from exc
    if row is None:
        raise unauthorized()
    response.headers["Cache-Control"] = "private, no-store"
    return DispatchHealth.model_validate({"scope": scope, **row})
