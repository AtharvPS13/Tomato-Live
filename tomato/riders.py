"""Rider heartbeats and the spatial lookup shared with dispatch."""

import asyncio
from collections.abc import Sequence
from datetime import datetime
from typing import Annotated, Any, Final, Literal, NamedTuple
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from tomato.auth import Actor, Commands, CurrentActor, Database, Role, TokenClaims, unauthorized
from tomato.commands import CommandPool
from tomato.errors import ErrorResponse
from tomato.evaluation import Point
from tomato.reservations import PICKUP_RADIUS_M as PICKUP_RADIUS_M

router = APIRouter(
    prefix="/api/riders/{rider_id}",
    tags=["Riders"],
    responses={status: {"model": ErrorResponse} for status in (401, 403, 409, 503)},
)


def check_rider(rider_id: UUID, actor: Actor) -> None:
    actor.require_role(Role.RIDER)
    if actor.id != rider_id:
        raise HTTPException(403, "Access denied")


async def own_rider(rider_id: UUID, actor: CurrentActor) -> UUID:
    check_rider(rider_id, actor)
    return rider_id


OwnRider = Annotated[UUID, Depends(own_rider)]


class Ping(Point):
    sequence: int | None = Field(default=None, ge=0, le=2**63 - 1)


class Receipt(BaseModel):
    received_at: datetime
    revision: int


# One row per distinct rider. The join keeps disabled and out-of-scope
# accounts out of the write, while the LEFT JOIN preserves stale outcomes.
# Acquire location locks in a stable order across concurrent batches.
STORE: Final = """
    WITH fixes AS (
        SELECT id, lat, lng, seq
        FROM unnest(CAST(%(ids)s AS uuid[]), CAST(%(lat)s AS float8[]),
                    CAST(%(lng)s AS float8[]), CAST(%(seq)s AS bigint[])) AS f(id,lat,lng,seq)
        JOIN actors USING (id)
        WHERE role='rider' AND enabled AND (NOT is_eval OR %(enable_eval)s)
    ), stored AS (
        INSERT INTO rider_locations AS cur (rider_id, position, device_sequence)
        SELECT id, ST_SetSRID(ST_MakePoint(lng,lat),4326)::geography, seq
        FROM fixes ORDER BY id
        ON CONFLICT (rider_id) DO UPDATE SET
            position = excluded.position,
            received_at = greatest(cur.received_at, excluded.received_at),
            revision = cur.revision + 1,
            device_sequence = coalesce(excluded.device_sequence, cur.device_sequence)
        WHERE CASE WHEN excluded.device_sequence IS NULL
            THEN excluded.received_at >= greatest(cur.received_at, cur.pending_at)
            ELSE cur.device_sequence IS NULL
                 OR excluded.device_sequence > cur.device_sequence END
        RETURNING rider_id, received_at, revision, pending_at
    )
    SELECT id, received_at, revision, pending_at FROM fixes
    LEFT JOIN stored ON rider_id=id
"""


class LocationWriter:
    """Share a commit across concurrent riders without dropping individual fixes."""

    def __init__(self, db: CommandPool, enable_eval: bool) -> None:
        self.db = db
        self.enable_eval = enable_eval
        self.slots = asyncio.Semaphore(2)
        self.pending: dict[UUID, Ping] = {}
        self.current: asyncio.Task[dict[UUID, dict[str, Any]]] | None = None
        self.active: set[asyncio.Task[dict[UUID, dict[str, Any]]]] = set()

    async def write(self, rider: UUID, ping: Ping) -> dict[str, Any] | None:
        # No await between selecting a batch and joining it. Never let one
        # UPSERT touch the same target twice, even for unsequenced fixes.
        if self.current is None or rider in self.pending or len(self.pending) >= 32:
            if len(self.active) >= 32:
                raise HTTPException(503, "Location writer busy")
            self.pending = {}
            self.current = asyncio.create_task(self._flush(self.pending))
            self.active.add(self.current)
            self.current.add_done_callback(self._done)
        self.pending[rider] = ping
        # A disconnected rider cannot cancel another rider's write.
        rows = await asyncio.shield(self.current)
        return rows.get(rider)

    def _done(self, task: asyncio.Task[dict[UUID, dict[str, Any]]]) -> None:
        self.active.discard(task)
        if not task.cancelled():
            task.exception()  # Retrieve errors even if all waiters disconnected.

    async def drain(self) -> None:
        await asyncio.gather(*self.active, return_exceptions=True)

    async def _flush(self, batch: dict[UUID, Ping]) -> dict[UUID, dict[str, Any]]:
        await asyncio.sleep(0.003)
        if batch is self.pending:
            self.pending = {}
            self.current = None
        async with self.slots:
            result = await self.db.query(
                STORE,
                {
                    "ids": list(batch),
                    "lat": [p.lat for p in batch.values()],
                    "lng": [p.lng for p in batch.values()],
                    "seq": [p.sequence for p in batch.values()],
                    "enable_eval": self.enable_eval,
                },
            )
            return {row["id"]: row for row in result}


@router.post(
    "/location",
    responses={202: {"model": Receipt, "description": "Waiting for a confirming GPS fix"}},
)
async def location(
    rider_id: UUID,
    data: Ping,
    claims: TokenClaims,
    request: Request,
    response: Response,
) -> Receipt:
    """Send lat and lng every five seconds. An optional sequence must increase.

    A 202 receipt refers to the previous reliable fix. Send a new sample at
    the normal cadence to confirm the movement.
    """
    check_rider(rider_id, claims)
    writer: LocationWriter = request.app.state.locations
    row = await writer.write(rider_id, data)
    if row is None:
        raise unauthorized()
    if row["revision"] is None:
        raise HTTPException(409, "Stale rider location")
    if row["pending_at"] is not None:
        response.status_code = 202
    return Receipt.model_validate(row)


class Candidate(NamedTuple):
    rider_id: UUID
    slot_no: int


async def nearest_rider(
    conn: AsyncConnection, order_id: UUID, excluded: Sequence[UUID] = ()
) -> Candidate | None:
    """Find a free slot on the closest eligible rider in one statement snapshot."""
    result = await conn.execute(
        text("""
            SELECT rider_id, slot_no FROM nearest_free_slot(
                :order, :radius, CAST(:excluded AS uuid[]), false, clock_timestamp()
            )
        """),
        {"order": order_id, "radius": PICKUP_RADIUS_M, "excluded": list(excluded)},
    )
    row = result.one_or_none()
    return Candidate(row.rider_id, row.slot_no) if row else None


class Assignment(BaseModel):
    id: UUID
    status: Literal["READY", "PICKED_UP"]
    restaurant: str | None


@router.get("/assignments")
async def assignments(rider: OwnRider, db: Database, response: Response) -> list[Assignment]:
    """Recover the current rider's accepted deliveries, including after a reload."""
    response.headers["Cache-Control"] = "private, no-store"
    async with db.connect() as conn:
        rows = await conn.execute(
            text("""
                SELECT o.id, o.status, o.basket->>'restaurant' AS restaurant
                FROM offers f JOIN orders o ON o.id=f.order_id
                WHERE f.rider_id=:rider AND f.state='ASSIGNED'
                    AND o.status IN ('READY','PICKED_UP')
                ORDER BY f.accepted_at, f.id
            """),
            {"rider": rider},
        )
        return [Assignment.model_validate(row) for row in rows.mappings()]


@router.get("/assignments/{order_id}/pin")
async def delivery_pin(
    order_id: UUID,
    rider_id: UUID,
    actor: TokenClaims,
    db: Commands,
    request: Request,
    response: Response,
) -> Point:
    """Return the fixed checkout point only during this rider's delivery leg."""
    check_rider(rider_id, actor)
    response.headers["Cache-Control"] = "private, no-store"
    # Check the live account and its reservation in one statement snapshot.
    rows = await db.query(
        """
        SELECT ST_Y(o.dropoff::geometry) AS lat, ST_X(o.dropoff::geometry) AS lng
        FROM actors a
        LEFT JOIN offers f ON f.rider_id=a.id AND f.order_id=%(order)s AND f.state='ASSIGNED'
        LEFT JOIN orders o ON o.id=f.order_id AND o.status='PICKED_UP'
        WHERE a.id=%(rider)s AND a.role='rider' AND a.enabled
          AND (NOT a.is_eval OR %(enable_eval)s)
        """,
        {"order": order_id, "rider": rider_id, "enable_eval": request.app.state.enable_eval},
    )
    if not rows:
        raise unauthorized()
    if rows[0]["lat"] is None:
        raise HTTPException(403, "Access denied")
    return Point.model_validate(rows[0])
