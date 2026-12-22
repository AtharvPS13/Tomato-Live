"""Short database-only matching transactions. An offer owns one real rider slot."""

import logging
import random
from uuid import UUID

from sqlalchemy import RowMapping, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from tomato.offers import milestone, resolve
from tomato.orders import live_offer, lock_order
from tomato.riders import PICKUP_RADIUS_M, nearest_rider

logger = logging.getLogger(__name__)


async def limits(conn: AsyncConnection) -> None:
    await conn.execute(text("SET LOCAL lock_timeout = '250ms'"))
    await conn.execute(text("SET LOCAL statement_timeout = '2s'"))


async def defer(conn: AsyncConnection, job: RowMapping, reason: str, delay: float) -> None:
    await conn.execute(
        text("""
            UPDATE dispatch_jobs SET run_at=clock_timestamp()+:delay*interval '1 second',
                wait_reason=:reason, supply_waits=supply_waits+:miss
            WHERE id=:id
        """),
        {"delay": delay, "id": job["id"], "reason": reason, "miss": int(reason == "NO_SUPPLY")},
    )


class Rerank(Exception):
    """Rollback this candidate's savepoint to release its profile lock."""


async def reserve(conn: AsyncConnection, job: RowMapping) -> None:
    order_id = job["order_id"]
    order = await lock_order(conn, order_id)
    if order["status"] != "READY" or await live_offer(conn, order_id) is not None:
        await conn.execute(text("DELETE FROM dispatch_jobs WHERE id=:id"), {"id": job["id"]})
        return

    history = (
        await conn.execute(
            text("""
            SELECT attempt_round, array_agg(rider_id) AS skipped,
                max(released_at) + interval '5 seconds' <= clock_timestamp() AS cooled
            FROM offers WHERE order_id=:id AND state IN ('EXPIRED','REVOKED')
            GROUP BY attempt_round ORDER BY attempt_round DESC LIMIT 1
        """),
            {"id": order_id},
        )
    ).one_or_none()
    skipped = history.skipped if history else []
    for _ in range(3):
        attempt = history.attempt_round if history else 1
        candidate = await nearest_rider(conn, order_id, skipped)
        if candidate is None and history and history.cooled:
            candidate = await nearest_rider(conn, order_id)
            if candidate is not None:
                attempt = history.attempt_round + 1
        if candidate is None:
            low, high = [(0.5, 1.5), (1, 3), (3, 5)][min(job["supply_waits"], 2)]
            await defer(conn, job, "NO_SUPPLY", random.uniform(low, high))
            return
        try:
            async with conn.begin_nested():
                await conn.execute(
                    text("SELECT id FROM actors WHERE id=:rider FOR UPDATE"),
                    {"rider": candidate.rider_id},
                )
                # Never skip a closer, briefly locked rider. Reread after acquiring the lock.
                current = await nearest_rider(conn, order_id, skipped)
                if current is None and history and history.cooled:
                    current = await nearest_rider(conn, order_id)
                if current != candidate:
                    raise Rerank
                await conn.execute(
                    text("""
                        INSERT INTO offers (order_id,rider_id,slot_no,attempt_round)
                        VALUES (:order,:rider,:slot,:attempt)
                    """),
                    {
                        "order": order_id,
                        "rider": candidate.rider_id,
                        "slot": candidate.slot_no,
                        "attempt": attempt,
                    },
                )
                await milestone(conn, order_id, candidate.rider_id, "OFFERED")
                await conn.execute(
                    text("DELETE FROM dispatch_jobs WHERE id=:id"), {"id": job["id"]}
                )
            return
        except Rerank:
            continue
    await defer(conn, job, "CONTENTION", random.uniform(0.05, 0.2))


async def match_once(engine: AsyncEngine, *, enable_eval: bool) -> bool:
    async with engine.begin() as conn:
        await limits(conn)
        result = await conn.execute(
            text("""
                SELECT j.id, j.order_id, j.attempts, j.supply_waits
                FROM dispatch_jobs j JOIN orders o ON o.id=j.order_id
                JOIN actors a ON a.id=o.restaurant_id
                WHERE j.kind='match' AND j.failed_at IS NULL AND j.run_at<=statement_timestamp()
                    AND (NOT a.is_eval OR :enable_eval)
                ORDER BY o.ready_at, j.run_at, j.id LIMIT 1 FOR UPDATE OF j SKIP LOCKED
            """),
            {"enable_eval": enable_eval},
        )
        job = result.mappings().one_or_none()
        if job is None:
            return False
        try:
            async with conn.begin_nested():
                await reserve(conn, job)
        except Exception as exc:
            if isinstance(exc, DBAPIError):
                if exc.connection_invalidated:
                    raise
                if getattr(exc.orig, "sqlstate", None) in ("55P03", "40P01"):
                    await defer(conn, job, "CONTENTION", random.uniform(0.05, 0.2))
                    return True
            # Keep the outer claim. The savepoint already undid any partial allocation.
            attempts = job["attempts"] + 1
            await conn.execute(
                text("""
                    UPDATE dispatch_jobs SET attempts=:attempts, wait_reason='ERROR',
                        failed_at=CASE WHEN :attempts>=5 THEN clock_timestamp() END,
                        run_at=clock_timestamp()+:delay*interval '1 second'
                    WHERE id=:id
                """),
                {"attempts": attempts, "delay": 2 ** min(attempts - 1, 4), "id": job["id"]},
            )
            logger.error(
                "Dispatch job %s failed (%s), attempt %d%s",
                job["id"],
                type(exc).__name__,
                attempts,
                ", quarantined" if attempts >= 5 else "",
            )
        return True


async def sweep(engine: AsyncEngine, *, enable_eval: bool) -> None:
    async with engine.begin() as conn:
        await limits(conn)
        ids = list(
            await conn.scalars(
                text("""
                SELECT f.id FROM offers f JOIN actors a ON a.id=f.rider_id
                LEFT JOIN rider_locations l USING (rider_id)
                WHERE f.state='PENDING' AND (NOT a.is_eval OR :enable_eval)
                    AND (f.expires_at<=statement_timestamp() OR NOT a.enabled
                        OR l.received_at IS NULL
                        OR l.received_at<=statement_timestamp()-interval '60 seconds')
                ORDER BY f.expires_at,f.id LIMIT 64
            """),
                {"enable_eval": enable_eval},
            )
        )
    # Reading IDs does not take offer locks ahead of the order and rider.
    for offer_id in ids:
        try:
            async with engine.begin() as conn:
                await limits(conn)
                await resolve(conn, offer_id)
        except DBAPIError as exc:
            if exc.connection_invalidated:
                raise
            logger.warning("Retrying offer %s after %s", offer_id, type(exc).__name__)


async def wake_waiters(conn: AsyncConnection, *, enable_eval: bool) -> None:
    """Advance nearby existing jobs only. A wakeup grants no rights to a rider."""
    await conn.execute(
        text("""
            WITH signals AS (
                DELETE FROM dispatch_wakeups WHERE rider_id IN (
                    SELECT w.rider_id FROM dispatch_wakeups w JOIN actors a ON a.id=w.rider_id
                    WHERE w.due_at<=statement_timestamp() AND (NOT a.is_eval OR :enable_eval)
                    ORDER BY w.due_at LIMIT 20 FOR UPDATE OF w SKIP LOCKED
                ) RETURNING rider_id
            ), available AS (
                SELECT w.rider_id,a.is_eval,count(*) AS free
                FROM signals w JOIN rider_slots s USING (rider_id)
                JOIN actors a ON a.id=w.rider_id
                WHERE a.enabled AND NOT EXISTS (
                    SELECT 1 FROM offers f WHERE f.rider_id=w.rider_id AND f.slot_no=s.slot_no
                        AND f.state IN ('PENDING','ASSIGNED')
                ) GROUP BY w.rider_id,a.is_eval
            ), nearby AS (
                SELECT DISTINCT jobs.id FROM available r JOIN rider_locations l USING (rider_id)
                CROSS JOIN LATERAL (
                    SELECT j.id FROM dispatch_jobs j JOIN orders o ON o.id=j.order_id
                    JOIN actors a ON a.id=o.restaurant_id
                    WHERE j.kind='match' AND j.wait_reason='NO_SUPPLY' AND j.failed_at IS NULL
                        AND j.run_at>statement_timestamp() AND o.status='READY'
                        AND a.is_eval=r.is_eval AND ST_DWithin(o.pickup,l.position,:radius,false)
                    ORDER BY o.ready_at,j.id LIMIT r.free
                ) jobs
                WHERE l.received_at>statement_timestamp()-interval '60 seconds'
            )
            UPDATE dispatch_jobs SET run_at=statement_timestamp() WHERE id IN (
                SELECT j.id FROM dispatch_jobs j JOIN nearby USING(id)
                WHERE j.wait_reason='NO_SUPPLY' AND j.failed_at IS NULL
                LIMIT 20 FOR UPDATE OF j SKIP LOCKED
            )
        """),
        {"radius": PICKUP_RADIUS_M, "enable_eval": enable_eval},
    )


async def reconcile(conn: AsyncConnection, *, enable_eval: bool) -> None:
    """Repair missing work without reviving failed jobs or overlapping live offers."""
    ids: list[UUID] = list(
        await conn.scalars(
            text("""
            SELECT o.id FROM orders o JOIN actors a ON a.id=o.restaurant_id
            WHERE o.status='READY' AND (NOT a.is_eval OR :enable_eval)
                AND NOT EXISTS (SELECT 1 FROM dispatch_jobs WHERE order_id=o.id AND kind='match')
                AND NOT EXISTS (SELECT 1 FROM offers WHERE order_id=o.id
                    AND state IN ('PENDING','ASSIGNED'))
            ORDER BY o.ready_at LIMIT 20 FOR UPDATE OF o SKIP LOCKED
        """),
            {"enable_eval": enable_eval},
        )
    )
    if ids:
        await conn.execute(
            text("""
            INSERT INTO dispatch_jobs (kind,order_id)
            SELECT 'match',id FROM orders o WHERE id=ANY(:ids) AND status='READY'
                AND NOT EXISTS (SELECT 1 FROM dispatch_jobs WHERE order_id=o.id AND kind='match')
                AND NOT EXISTS (SELECT 1 FROM offers WHERE order_id=o.id
                    AND state IN ('PENDING','ASSIGNED'))
            ON CONFLICT DO NOTHING
        """),
            {"ids": ids},
        )
    oldest = await conn.scalar(
        text("""
        SELECT j.id FROM dispatch_jobs j JOIN orders o ON o.id=j.order_id
        JOIN actors a ON a.id=o.restaurant_id
        WHERE j.failed_at IS NULL AND j.kind='match' AND o.status='READY'
            AND (NOT a.is_eval OR :enable_eval) AND o.ready_at < now() - interval '2 minutes'
        ORDER BY o.ready_at LIMIT 1
    """),
        {"enable_eval": enable_eval},
    )
    if oldest is not None:
        logger.warning("Dispatch job %s waiting more than two minutes", oldest)
