"""Rider heartbeats and the spatial lookup shared with dispatch."""

from collections.abc import AsyncIterator, Sequence
from datetime import datetime
from typing import Annotated, NamedTuple
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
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


@router.post(
    "/location",
    dependencies=[Depends(limit_gps_writes)],
    responses={202: {"model": Receipt, "description": "Waiting for a confirming GPS fix"}},
)
async def location(
    rider_id: UUID,
    data: Ping,
    claims: TokenClaims,
    db: Database,
    request: Request,
    response: Response,
) -> Receipt:
    """Send lat and lng every five seconds. An optional sequence must increase.

    A 202 receipt refers to the previous reliable fix. Send a new sample at
    the normal cadence to confirm the movement.
    """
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
                        THEN excluded.received_at >= greatest(cur.received_at, cur.pending_at)
                        ELSE cur.device_sequence IS NULL
                             OR excluded.device_sequence > cur.device_sequence END
                    RETURNING received_at, revision, pending_at
                )
                SELECT received_at, revision, pending_at FROM rider LEFT JOIN stored ON true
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
