"""Resolve an exact pending reservation under the order, rider and offer locks."""

from uuid import UUID

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from tomato.auth import Database
from tomato.errors import ErrorResponse
from tomato.orders import Order, lock_order, record_event, transact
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


async def milestone(conn: AsyncConnection, order_id: UUID, rider: UUID, kind: str) -> None:
    row = await conn.execute(
        text("""
            UPDATE orders SET version = version + 1 WHERE id=:id
            RETURNING id, status, total, payment_status, version
        """),
        {"id": order_id},
    )
    await record_event(conn, Order.model_validate(row.mappings().one()), kind, rider)


async def resolve(
    conn: AsyncConnection, offer_id: UUID, *, caller: UUID | None = None
) -> Offer | None:
    """The sweep may expire a pending offer. Only the owner can accept one."""
    target = (
        await conn.execute(
            text("SELECT rider_id, order_id FROM offers WHERE id=:id"), {"id": offer_id}
        )
    ).one_or_none()
    if target is None or (caller is not None and target.rider_id != caller):
        if caller is not None:
            raise HTTPException(403, "Access denied")
        return None

    order = await lock_order(conn, target.order_id)
    params = {"id": offer_id, "rider": target.rider_id, "order": target.order_id}
    await conn.execute(text("SELECT id FROM actors WHERE id=:rider FOR UPDATE"), params)
    state = await conn.scalar(
        text("""
            SELECT state FROM offers
            WHERE id=:id AND rider_id=:rider AND order_id=:order FOR UPDATE
        """),
        params,
    )
    offer = Offer(offer_id=offer_id, order_id=target.order_id)
    if state == "ASSIGNED" and caller is not None:
        return offer
    if state != "PENDING" or order["status"] != "READY":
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
            )
            UPDATE offers SET state=next_state,
                accepted_at=CASE WHEN next_state='ASSIGNED' THEN t END,
                released_at=CASE WHEN next_state<>'ASSIGNED' THEN t END
            FROM decision WHERE id=:id AND state='PENDING' AND next_state IS NOT NULL
            RETURNING state
        """),
        {**params, "accept": caller is not None},
    )
    if outcome is None:
        return None
    if outcome == "ASSIGNED":
        await milestone(conn, target.order_id, target.rider_id, "ASSIGNED")
        return offer
    kind = "OFFER_EXPIRED" if outcome == "EXPIRED" else "RIDER_OFFLINE"
    await milestone(conn, target.order_id, target.rider_id, kind)
    await conn.execute(
        text("INSERT INTO dispatch_jobs (kind,order_id) VALUES ('match',:order)"), params
    )
    return None


@router.post("/{offer_id}/accept")
async def accept(offer_id: UUID, rider: OwnRider, db: Database) -> Offer:
    """Accept once. Replays of a live assignment return the same reservation."""
    result = await transact(db, lambda conn: resolve(conn, offer_id, caller=rider))
    # A late acceptance may itself have released a stale offer. Commit it before 409.
    if result is None:
        raise HTTPException(409, "Offer no longer available")
    return result
