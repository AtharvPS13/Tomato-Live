"""Resolve an exact pending reservation under the order, rider and offer locks."""

from uuid import UUID

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from tomato.auth import Database
from tomato.errors import ErrorResponse
from tomato.orders import transact
from tomato.riders import OwnRider

router = APIRouter(
    prefix="/api/riders/{rider_id}/offers",
    tags=["Riders"],
    responses={status: {"model": ErrorResponse} for status in (401, 403, 409, 503)},
)


class Offer(BaseModel):
    offer_id: UUID
    order_id: UUID


class Pending(BaseModel):
    offers: list[Offer]


@router.get("")
async def pending(rider: OwnRider, db: Database, response: Response) -> Pending:
    """List only the signed-in rider's current, actionable offers."""
    response.headers["Cache-Control"] = "no-store"
    async with db.connect() as conn:
        rows = await conn.execute(
            text("""
                SELECT f.id AS offer_id, f.order_id FROM offers f
                JOIN rider_locations l USING (rider_id)
                WHERE f.rider_id=:rider AND f.state='PENDING'
                    AND f.expires_at > clock_timestamp()
                    AND l.received_at > clock_timestamp() - interval '60 seconds'
                ORDER BY f.expires_at, f.id
            """),
            {"rider": rider},
        )
    return Pending(offers=[Offer.model_validate(row) for row in rows.mappings()])


async def resolve(
    conn: AsyncConnection, offer_id: UUID, *, caller: UUID | None = None
) -> Offer | None:
    """The sweep may expire a pending offer. Only the owner can accept one."""
    # Scope the lookup before taking the order lock. The rider and order on
    # an offer are immutable. Its state may change while waiting for the lock.
    result = await conn.execute(
        text("""
            SELECT f.rider_id, f.order_id, o.status
            FROM offers f JOIN orders o ON o.id=f.order_id
            WHERE f.id=:id AND (CAST(:caller AS uuid) IS NULL OR f.rider_id=:caller)
            FOR UPDATE OF o
        """),
        {"id": offer_id, "caller": caller},
    )
    target = result.one_or_none()
    if target is None:
        if caller is not None:
            raise HTTPException(403, "Access denied")
        return None

    params = {"id": offer_id, "rider": target.rider_id, "order": target.order_id}
    state = await conn.scalar(
        text("""
            WITH rider AS MATERIALIZED (
                SELECT id FROM actors WHERE id=:rider FOR NO KEY UPDATE
            )
            SELECT f.state FROM offers f JOIN rider r ON r.id=f.rider_id
            WHERE f.id=:id AND f.order_id=:order FOR UPDATE OF f
        """),
        params,
    )
    offer = Offer(offer_id=offer_id, order_id=target.order_id)
    if state == "ASSIGNED" and caller is not None:
        return offer
    if state != "PENDING" or target.status != "READY":
        return None

    # Sample the database clock after all lock waits. The deadline and GPS
    # check use the same instant as the transition recorded on the offer.
    outcome = await conn.scalar(
        text("""
            WITH instant AS MATERIALIZED (SELECT clock_timestamp() AS t),
            decision AS (
                SELECT t, CASE
                    WHEN f.expires_at <= t THEN 'EXPIRED'
                    WHEN NOT EXISTS (
                        SELECT 1 FROM rider_locations l JOIN actors a ON a.id=l.rider_id
                        WHERE a.id=:rider AND a.enabled
                            AND l.received_at > t - interval '60 seconds'
                    ) THEN 'REVOKED'
                    WHEN :accept THEN 'ASSIGNED'
                END AS next_state
                FROM instant, offers f WHERE f.id=:id AND f.state='PENDING'
            ), resolved AS (
                UPDATE offers SET state=next_state,
                    accepted_at=CASE WHEN next_state='ASSIGNED' THEN t END,
                    released_at=CASE WHEN next_state<>'ASSIGNED' THEN t END
                FROM decision WHERE id=:id AND state='PENDING' AND next_state IS NOT NULL
                RETURNING state, accepted_at
            ), changed AS (
                UPDATE orders SET version=version+1,
                    initial_eta_at=coalesce(initial_eta_at, CASE WHEN state='ASSIGNED' THEN
                        resolved.accepted_at + make_interval(mins => (
                            SELECT travel_minutes(pickup,dropoff,l.position,false,l.speed_kmh)
                            FROM rider_locations l WHERE l.rider_id=:rider
                        ))
                    END)
                FROM resolved WHERE id=:order
                RETURNING id, version, resolved.state
            ), logged AS (
                INSERT INTO order_events (order_id, version, kind, actor_id)
                SELECT id, version, CASE state
                    WHEN 'EXPIRED' THEN 'OFFER_EXPIRED'
                    WHEN 'REVOKED' THEN 'RIDER_OFFLINE'
                    ELSE 'ASSIGNED'
                END, :rider FROM changed
            ), queued AS (
                INSERT INTO dispatch_jobs (kind, order_id)
                SELECT 'match', id FROM changed WHERE state IN ('EXPIRED','REVOKED')
            )
            SELECT state FROM changed
        """),
        {**params, "accept": caller is not None},
    )
    return offer if outcome == "ASSIGNED" else None


@router.post("/{offer_id}/accept")
async def accept(offer_id: UUID, rider: OwnRider, db: Database) -> Offer:
    """Accept once. Replays of a live assignment return the same reservation."""
    result = await transact(db, lambda conn: resolve(conn, offer_id, caller=rider))
    # A late acceptance may itself have released a stale offer. Commit it before 409.
    if result is None:
        raise HTTPException(409, "Offer no longer available")
    return result
