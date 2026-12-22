"""Rider heartbeats and the spatial lookup shared with dispatch."""

from collections.abc import AsyncIterator, Sequence
from datetime import datetime
from typing import Annotated, NamedTuple
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from tomato.auth import Actor, CurrentActor, Database, Role, TokenClaims, unauthorized
from tomato.errors import ErrorResponse
from tomato.evaluation import Point

router = APIRouter(
    prefix="/api/riders/{rider_id}",
    tags=["Riders"],
    responses={status: {"model": ErrorResponse} for status in (401, 403, 409, 503)},
)
PICKUP_RADIUS_M = 3000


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


async def limit_gps_writes(request: Request) -> AsyncIterator[None]:
    # Leave database connections available for order transitions and acceptance.
    async with request.app.state.gps_writes:
        yield


@router.post("/location", dependencies=[Depends(limit_gps_writes)])
async def location(
    rider_id: UUID, data: Ping, claims: TokenClaims, db: Database, request: Request
) -> Receipt:
    """Send lat and lng every five seconds. An optional sequence must increase."""
    check_rider(rider_id, claims)
    # Check the active account in the write itself. A burst of GPS updates
    # needs only one pool checkout per ping and cannot use a cached account.
    async with db.begin() as conn:
        result = await conn.execute(
            text("""
                WITH rider AS (
                    SELECT id FROM actors WHERE id=:id AND role='rider' AND enabled
                        AND (NOT is_eval OR :enable_eval)
                ), stored AS (
                    INSERT INTO rider_locations AS cur (rider_id, position, device_sequence)
                    SELECT id, ST_SetSRID(ST_MakePoint(:lng,:lat),4326)::geography, :seq
                    FROM rider
                    ON CONFLICT (rider_id) DO UPDATE SET
                        position = excluded.position,
                        received_at = greatest(cur.received_at, excluded.received_at),
                        revision = cur.revision + 1,
                        device_sequence = coalesce(excluded.device_sequence, cur.device_sequence)
                    WHERE CASE WHEN excluded.device_sequence IS NULL
                        THEN excluded.received_at >= cur.received_at
                        ELSE cur.device_sequence IS NULL
                             OR excluded.device_sequence > cur.device_sequence END
                    RETURNING received_at, revision
                )
                SELECT received_at, revision FROM rider LEFT JOIN stored ON true
            """),
            {
                "id": rider_id,
                "lat": data.lat,
                "lng": data.lng,
                "seq": data.sequence,
                "enable_eval": request.app.state.enable_eval,
            },
        )
        row = result.mappings().one_or_none()
        if row is None:
            raise unauthorized()
        if row["revision"] is None:
            raise HTTPException(409, "Stale rider location")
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
            SELECT a.id, slot.slot_no
            FROM orders o
            JOIN actors restaurant ON restaurant.id = o.restaurant_id
            JOIN rider_locations loc ON ST_DWithin(loc.position, o.pickup, :radius, false)
            JOIN actors a ON a.id = loc.rider_id AND a.is_eval = restaurant.is_eval
            JOIN LATERAL (
                SELECT s.slot_no FROM rider_slots s
                WHERE s.rider_id = a.id AND NOT EXISTS (
                    SELECT 1 FROM offers r
                    WHERE r.rider_id = s.rider_id AND r.slot_no = s.slot_no
                        AND r.state IN ('PENDING', 'ASSIGNED')
                )
                ORDER BY s.slot_no LIMIT 1
            ) slot ON true
            WHERE o.id = :order AND a.enabled AND a.role = 'rider'
                AND loc.received_at > statement_timestamp() - interval '60 seconds'
                AND a.id <> ALL(CAST(:excluded AS uuid[]))
            ORDER BY loc.position <-> o.pickup, a.id
            LIMIT 1
        """),
        {"order": order_id, "radius": PICKUP_RADIUS_M, "excluded": list(excluded)},
    )
    row = result.one_or_none()
    return Candidate(row.id, row.slot_no) if row else None
