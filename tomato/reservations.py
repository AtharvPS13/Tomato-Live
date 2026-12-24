"""Shared slot resolution for the worker and authenticated rider requests."""

from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

PICKUP_RADIUS_M = 3000


class OfferAccessDenied(Exception):
    pass


class Offer(BaseModel):
    offer_id: UUID
    order_id: UUID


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
            raise OfferAccessDenied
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
