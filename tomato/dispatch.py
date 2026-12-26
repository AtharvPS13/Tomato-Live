"""Short database-only matching transactions. An offer owns one real rider slot."""

import logging
import random
from uuid import UUID

from sqlalchemy import RowMapping, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from tomato.reservations import PICKUP_RADIUS_M, resolve

logger = logging.getLogger(__name__)


async def limits(
    conn: AsyncConnection, *, enable_pickup_eta: bool = False, enable_fleet_traffic: bool = False
) -> None:
    # Keep the policy local to this transaction, including the post-lock recheck.
    await conn.execute(
        text("""
        SELECT set_config('lock_timeout','250ms',true),
               set_config('statement_timeout','2s',true),
               set_config('tomato.pickup_eta',:pickup_eta,true)
    """),
        {"pickup_eta": "fleet" if enable_fleet_traffic else "on" if enable_pickup_eta else "off"},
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


async def match_once(
    engine: AsyncEngine,
    *,
    enable_eval: bool,
    enable_judging: bool = False,
    enable_pickup_eta: bool = False,
    enable_fleet_traffic: bool = False,
) -> bool:
    async with engine.begin() as conn:
        await limits(
            conn, enable_pickup_eta=enable_pickup_eta, enable_fleet_traffic=enable_fleet_traffic
        )
        result = await conn.execute(
            text("""
                WITH claimed AS MATERIALIZED (
                SELECT j.id, j.attempts, j.supply_waits, a.is_eval
                FROM dispatch_jobs j JOIN orders o ON o.id=j.order_id
                JOIN actors a ON a.id=o.restaurant_id
                WHERE j.kind='match' AND j.failed_at IS NULL AND j.run_at<=statement_timestamp()
                    AND (NOT a.is_eval OR :enable_eval)
                ORDER BY o.ready_at, j.run_at, j.id LIMIT 1 FOR UPDATE OF j SKIP LOCKED
                )
                SELECT claimed.*,
                    CASE WHEN is_eval AND :judging
                         THEN set_config('tomato.pickup_eta','off',true) END AS distance_only
                FROM claimed
            """),
            {"enable_eval": enable_eval, "judging": enable_judging},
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


# Materialize both locking selections before modifying their source rows.
# A nested-loop rescan of LIMIT ... SKIP LOCKED can otherwise pick more rows
# as earlier targets are deleted or updated by this same statement.
SUPPLY = """
due_signals AS MATERIALIZED (
    SELECT w.rider_id FROM dispatch_wakeups w JOIN actors a ON a.id=w.rider_id
    WHERE w.due_at<=statement_timestamp() AND (NOT a.is_eval OR :enable_eval)
    ORDER BY w.due_at, w.rider_id LIMIT 20 FOR UPDATE OF w SKIP LOCKED
), signals AS (
    DELETE FROM dispatch_wakeups w USING due_signals d
    WHERE w.rider_id=d.rider_id RETURNING w.rider_id
), available AS (
    SELECT w.rider_id,a.is_eval,a.is_demo,count(*) AS free
    FROM signals w JOIN rider_slots s USING (rider_id)
    JOIN actors a ON a.id=w.rider_id
    WHERE a.enabled AND NOT EXISTS (
        SELECT 1 FROM offers f WHERE f.rider_id=w.rider_id AND f.slot_no=s.slot_no
            AND f.state IN ('PENDING','ASSIGNED')
    ) GROUP BY w.rider_id,a.is_eval,a.is_demo
), supply AS (
    SELECT r.rider_id,r.is_eval,r.is_demo,l.position,r.free
    FROM available r JOIN rider_locations l USING (rider_id)
    WHERE l.received_at>statement_timestamp()-interval '60 seconds'
)
"""

ORDINARY_WAKE = text(
    "WITH "
    + SUPPLY
    + """
, selected_jobs AS MATERIALIZED (
    SELECT j.id FROM dispatch_jobs j JOIN orders o ON o.id=j.order_id
    JOIN actors a ON a.id=o.restaurant_id
    WHERE j.kind='match' AND j.wait_reason='NO_SUPPLY' AND j.failed_at IS NULL
        AND j.run_at>statement_timestamp() AND o.status='READY'
        AND EXISTS (
            SELECT 1 FROM supply s WHERE s.is_eval=a.is_eval AND s.is_demo=a.is_demo
                AND ST_DWithin(o.pickup,s.position,:radius,false)
        )
    ORDER BY o.ready_at,j.id
    LIMIT (SELECT least(20,coalesce(sum(free),0)) FROM supply)
    FOR UPDATE OF j SKIP LOCKED
)
UPDATE dispatch_jobs j SET run_at=statement_timestamp()
FROM selected_jobs s WHERE j.id=s.id
"""
)

SURGE_WAKE = text(
    "WITH RECURSIVE "
    + SUPPLY
    + """
    , oldest AS MATERIALIZED (
        -- Read a bounded prefix from ready_orders once. A dense hotspot
        -- can have thousands of rows inside every waking rider's radius.
        SELECT id, ready_at, pickup, restaurant_id FROM orders
        WHERE status='READY' AND EXISTS (SELECT FROM supply)
        ORDER BY ready_at, id LIMIT 64
    ), sampled AS MATERIALIZED (
        SELECT DISTINCT ON (j.id) j.id, j.ready_at, j.pickup, s.is_eval, s.is_demo
        FROM supply s CROSS JOIN LATERAL (
            WITH nearby AS MATERIALIZED (
                SELECT q.id, o.ready_at, o.pickup
                FROM oldest o JOIN dispatch_jobs q ON q.order_id=o.id
                JOIN actors a ON a.id=o.restaurant_id
                WHERE q.kind='match' AND q.wait_reason='NO_SUPPLY' AND q.failed_at IS NULL
                  AND q.run_at>statement_timestamp() AND a.is_eval=s.is_eval AND a.is_demo=s.is_demo
                  AND ST_DWithin(o.pickup,s.position,:radius,false)
                ORDER BY o.ready_at, q.id LIMIT 8 FOR UPDATE OF q SKIP LOCKED
            ), more AS MATERIALIZED (
                -- Fill a short sample through the partial pickup index.
                -- LIMIT 0 skips this scan when the oldest prefix suffices.
                SELECT q.id, o.ready_at, o.pickup
                FROM orders o JOIN dispatch_jobs q ON q.order_id=o.id
                JOIN actors a ON a.id=o.restaurant_id
                WHERE q.kind='match' AND q.wait_reason='NO_SUPPLY' AND q.failed_at IS NULL
                  AND q.run_at>statement_timestamp() AND o.status='READY'
                  AND a.is_eval=s.is_eval AND a.is_demo=s.is_demo
                  AND ST_DWithin(o.pickup,s.position,:radius,false)
                  AND NOT EXISTS (SELECT FROM nearby n WHERE n.id=q.id)
                ORDER BY o.ready_at, q.id LIMIT (SELECT 8-count(*) FROM nearby)
                FOR UPDATE OF q SKIP LOCKED
            )
            SELECT * FROM nearby UNION ALL SELECT * FROM more
        ) j
    ), demand AS (
        SELECT j.*, count(*) OVER (
            PARTITION BY j.is_eval, j.is_demo, ST_AsEWKB(j.pickup::geometry)
        ) AS waiting
        FROM sampled j
    ), edges AS MATERIALIZED (
        -- Compute alternatives across all waking riders, including those
        -- whose own sample was already full at a different pickup.
        SELECT j.id, j.ready_at, s.rider_id, s.free,
            floor(extract(epoch FROM statement_timestamp()-j.ready_at)) AS age_band,
            count(*) OVER (PARTITION BY j.id) AS alternatives,
            j.waiting::float8 / sum(s.free) OVER (PARTITION BY j.id) AS pressure,
            count(*) OVER (PARTITION BY s.rider_id) AS reachable
        FROM demand j JOIN supply s ON s.is_eval=j.is_eval AND s.is_demo=j.is_demo
            AND ST_DWithin(j.pickup,s.position,:radius,false)
    ), allocation(jobs, riders) AS (
        SELECT ARRAY[]::bigint[], ARRAY[]::uuid[]
        UNION ALL
        SELECT a.jobs || pick.id, a.riders || pick.rider_id
        FROM allocation a CROSS JOIN LATERAL (
            SELECT e.id, e.rider_id FROM edges e
            WHERE e.id <> ALL(a.jobs)
                AND cardinality(array_positions(a.riders, e.rider_id)) < e.free
            ORDER BY e.age_band DESC, e.alternatives, e.pressure DESC, e.ready_at,
                e.id, e.reachable, e.rider_id
            LIMIT 1
        ) pick
        WHERE cardinality(a.jobs)<20
    )
    UPDATE dispatch_jobs SET run_at=statement_timestamp()
    WHERE id IN (SELECT jobs[cardinality(jobs)] FROM allocation)
"""
)


async def wake_waiters(
    conn: AsyncConnection, *, enable_eval: bool, enable_surge_wakeups: bool = False
) -> None:
    """Advance nearby jobs only. A wakeup grants no rights to a rider."""
    params = {"radius": PICKUP_RADIUS_M, "enable_eval": enable_eval}
    if enable_surge_wakeups:
        # Most slot releases have no waiting orders. In the same statement
        # snapshot, consume only the usual bounded set of hints in that case.
        # When there is demand, leave every hint for the savepoint below.
        previous = await conn.scalar(
            text("""
                WITH demand AS MATERIALIZED (
                    SELECT 1 FROM dispatch_jobs
                    WHERE kind='match' AND wait_reason='NO_SUPPLY' AND failed_at IS NULL
                        AND run_at>statement_timestamp() LIMIT 1
                ), unused AS MATERIALIZED (
                    SELECT w.rider_id FROM dispatch_wakeups w JOIN actors a ON a.id=w.rider_id
                    WHERE w.due_at<=statement_timestamp() AND (NOT a.is_eval OR :enable_eval)
                        AND NOT EXISTS (SELECT FROM demand)
                    ORDER BY w.due_at, w.rider_id LIMIT 20 FOR UPDATE OF w SKIP LOCKED
                ), cleared AS (
                    DELETE FROM dispatch_wakeups w USING unused u WHERE w.rider_id=u.rider_id
                )
                SELECT current_setting('statement_timeout') FROM demand WHERE EXISTS (
                    SELECT 1 FROM dispatch_wakeups w JOIN actors a ON a.id=w.rider_id
                    WHERE w.due_at<=statement_timestamp() AND (NOT a.is_eval OR :enable_eval)
                )
            """),
            params,
        )
        if previous is None:
            return
        try:
            # A failed pass must restore both the consumed signals and
            # the caller's timeout, without rolling back a claimed probe.
            async with conn.begin_nested():
                await conn.execute(text("SET LOCAL statement_timeout='50ms'"))
                await conn.execute(SURGE_WAKE, params)
                await conn.execute(
                    text("SELECT set_config('statement_timeout',:previous,true)"),
                    {"previous": previous},
                )
            return
        except DBAPIError as exc:
            if exc.connection_invalidated:
                raise
            logger.warning("Surge wakeup failed (%s), using ordinary wakeups", type(exc).__name__)
    await conn.execute(ORDINARY_WAKE, params)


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
