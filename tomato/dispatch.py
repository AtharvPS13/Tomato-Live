"""Short database-only matching transactions. An offer owns one real rider slot."""

import logging
import random
from uuid import UUID

from sqlalchemy import RowMapping, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from tomato.offers import resolve
from tomato.riders import PICKUP_RADIUS_M

logger = logging.getLogger(__name__)


async def limits(conn: AsyncConnection) -> None:
    await conn.execute(
        text("""
        SELECT set_config('lock_timeout','250ms',true),
               set_config('statement_timeout','2s',true)
    """)
    )


async def defer(conn: AsyncConnection, job: RowMapping, reason: str, delay: float) -> None:
    await conn.execute(
        text("""
            UPDATE dispatch_jobs SET run_at=clock_timestamp()+:delay*interval '1 second',
                wait_reason=:reason, supply_waits=supply_waits+:miss
            WHERE id=:id
        """),
        {"delay": delay, "id": job["id"], "reason": reason, "miss": int(reason == "NO_SUPPLY")},
    )


async def reserve(conn: AsyncConnection, job: RowMapping) -> None:
    # Keep the job lock outside the handler savepoint so a fault can persist backoff.
    outcome = await conn.scalar(
        text("SELECT reserve_dispatch(:id, :radius)"),
        {"id": job["id"], "radius": PICKUP_RADIUS_M},
    )
    if outcome == "NO_SUPPLY":
        low, high = [(0.5, 1.5), (1, 3), (3, 5)][min(job["supply_waits"], 2)]
        await defer(conn, job, outcome, random.uniform(low, high))
    elif outcome == "CONTENTION":
        await defer(conn, job, outcome, random.uniform(0.05, 0.2))


async def match_once(engine: AsyncEngine, *, enable_eval: bool) -> bool:
    async with engine.begin() as conn:
        await limits(conn)
        result = await conn.execute(
            text("""
                SELECT j.id, j.attempts, j.supply_waits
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
            ), supply AS (
                SELECT r.is_eval,l.position,r.free
                FROM available r JOIN rider_locations l USING (rider_id)
                WHERE l.received_at>statement_timestamp()-interval '60 seconds'
            )
            UPDATE dispatch_jobs SET run_at=statement_timestamp() WHERE id IN (
                SELECT j.id FROM dispatch_jobs j JOIN orders o ON o.id=j.order_id
                JOIN actors a ON a.id=o.restaurant_id
                WHERE j.kind='match' AND j.wait_reason='NO_SUPPLY' AND j.failed_at IS NULL
                    AND j.run_at>statement_timestamp() AND o.status='READY'
                    AND EXISTS (
                        SELECT 1 FROM supply s WHERE s.is_eval=a.is_eval
                            AND ST_DWithin(o.pickup,s.position,:radius,false)
                    )
                ORDER BY o.ready_at,j.id
                LIMIT (SELECT least(20,coalesce(sum(free),0)) FROM supply)
                FOR UPDATE OF j SKIP LOCKED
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
