"""Real, delayed match jobs on a disposable PostGIS database."""

import asyncio
import os
from dataclasses import replace
from uuid import UUID

import pytest
from sqlalchemy import text

from tests.fleet import Fleet
from tomato import dispatch
from tomato.riders import PICKUP_RADIUS_M

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.integration,
    pytest.mark.skipif(os.environ.get("RUN_INTEGRATION") != "1", reason="requires PostGIS"),
    pytest.mark.parametrize("client", [True], indirect=True),
]


async def pickup(fleet: Fleet, lat: float) -> Fleet:
    response = await fleet.client.post(
        "/api/eval/actors",
        json={
            "customers": 0,
            "riders": 0,
            "restaurants": 1,
            "rider_capacity": 1,
            "near": {"lat": lat, "lng": 73.86},
        },
    )
    assert response.is_success
    actor = response.json()["restaurants"][0]
    restaurant = UUID(actor["id"])
    fleet.tokens[restaurant] = actor["token"]
    return replace(fleet, restaurant=restaurant)


async def position(fleet: Fleet, rider: UUID, lat: float) -> None:
    # Replace the synthetic starting fix without simulating an impossible jump.
    await fleet.execute("DELETE FROM rider_locations WHERE rider_id=:r", r=rider)
    assert (await fleet.ping(rider, lat=lat)).is_success


async def waiting(fleet: Fleet, orders: list[UUID]) -> None:
    await fleet.execute(
        """
        UPDATE dispatch_jobs SET run_at='infinity', wait_reason='NO_SUPPLY'
        WHERE order_id=ANY(:ids)
    """,
        ids=orders,
    )
    await fleet.execute(
        """
        UPDATE dispatch_wakeups SET due_at=now() WHERE rider_id=ANY(:ids)
    """,
        ids=fleet.riders,
    )


async def due(fleet: Fleet) -> set[UUID]:
    async with fleet.db.connect() as conn:
        return set(
            await conn.scalars(
                text("""
            SELECT order_id FROM dispatch_jobs j JOIN orders o ON o.id=j.order_id
            WHERE o.customer_id=:c AND j.run_at<=statement_timestamp()
        """),
                {"c": fleet.customer},
            )
        )


async def wake(fleet: Fleet, enabled: bool = True) -> None:
    async with fleet.db.begin() as conn:
        await dispatch.wake_waiters(conn, enable_eval=True, enable_surge_wakeups=enabled)


async def apply_surge_policy(fleet: Fleet) -> None:
    # Test the exact ranking independently of a busy runner taking the valid
    # timeout fallback. The worker budget and fallback have separate tests.
    async with fleet.db.begin() as conn:
        await dispatch.limits(conn)
        await conn.execute(dispatch.SURGE_WAKE, {"radius": PICKUP_RADIUS_M, "enable_eval": True})


@pytest.mark.parametrize("enabled", [False, True])
async def test_separated_areas(fleet: Fleet, enabled: bool) -> None:
    far = await pickup(fleet, 18.62)
    await position(fleet, fleet.riders[1], 18.62)
    old, older, quiet = await fleet.ready(), await fleet.ready(), await far.ready()
    await waiting(fleet, [old, older, quiet])
    if enabled:
        await apply_surge_policy(fleet)
    else:
        await wake(fleet, False)
    assert await due(fleet) == ({old, quiet} if enabled else {old, older})


async def same_band(fleet: Fleet, orders: list[UUID]) -> None:
    await waiting(fleet, orders)
    await fleet.execute(
        "UPDATE orders SET ready_at=statement_timestamp()-interval '2 seconds' WHERE id=ANY(:ids)",
        ids=orders,
    )


async def test_prioritize_only_reachable_rider_before_shared_pickup(fleet: Fleet) -> None:
    # The middle pickup has two alternatives. The outer two have one each.
    await position(fleet, fleet.riders[1], 18.56)
    middle = await pickup(fleet, 18.54)
    far = await pickup(fleet, 18.56)
    flexible, left, right = await middle.ready(), await fleet.ready(), await far.ready()
    await same_band(fleet, [flexible, left, right])
    await apply_surge_policy(fleet)
    assert await due(fleet) == {left, right}
    assert (
        await fleet.value("SELECT count(*) FROM offers WHERE rider_id=ANY(:ids)", ids=fleet.riders)
        == 0
    )


@pytest.mark.parametrize("fleet", [(1, 1)], indirect=True)
@pytest.mark.parametrize("older", [True, False])
async def test_pressure_within_age_band_and_no_starvation(fleet: Fleet, older: bool) -> None:
    busy = await pickup(fleet, 18.53)
    quiet, hot, next_hot = await fleet.ready(), await busy.ready(), await busy.ready()
    await same_band(fleet, [quiet, hot, next_hot])
    if older:
        await fleet.execute(
            "UPDATE orders SET ready_at=ready_at-interval '3 seconds' WHERE id=:o", o=quiet
        )
    await apply_surge_policy(fleet)
    assert await due(fleet) == {quiet if older else hot}


@pytest.mark.parametrize("fleet", [(1, 2)], indirect=True)
async def test_locked_job_duplicate_signals_and_concurrent_maintenance(fleet: Fleet) -> None:
    orders = [await fleet.ready() for _ in range(4)]
    await waiting(fleet, orders)
    for _ in range(2):
        await fleet.execute(
            """
            INSERT INTO dispatch_wakeups(rider_id,due_at) VALUES (:id,now())
            ON CONFLICT DO NOTHING
        """,
            id=fleet.riders[0],
        )
    async with fleet.db.begin() as block:
        await block.execute(
            text("SELECT id FROM dispatch_jobs WHERE order_id=:o FOR UPDATE"), {"o": orders[0]}
        )
        async with fleet.db.begin() as first:
            await dispatch.wake_waiters(first, enable_eval=True, enable_surge_wakeups=True)
            # A second transaction sees the old signal until commit, but must skip its lock.
            async with asyncio.timeout(2):
                await wake(fleet)
            assert not await due(fleet)
        assert await due(fleet) == set(orders[1:3])
    await asyncio.gather(wake(fleet), wake(fleet))
    assert await due(fleet) == set(orders[1:3])


@pytest.mark.parametrize("fleet", [(1, 1)], indirect=True)
@pytest.mark.parametrize(
    "state", ["stale", "missing", "disabled", "future", "pending", "assigned", "scope"]
)
async def test_no_eligible_wakeup(fleet: Fleet, state: str) -> None:
    from tests.test_dispatch import match
    from tests.test_tracking import assign

    rider = fleet.riders[0]
    if state in ("pending", "assigned"):
        held = await fleet.ready()
        if state == "assigned":
            await assign(fleet, held)
        else:
            await match(fleet)
    order = await fleet.ready()
    await waiting(fleet, [order])
    if state == "stale":
        await fleet.execute(
            "UPDATE rider_locations SET received_at=now()-interval '60 seconds' WHERE rider_id=:r",
            r=rider,
        )
    elif state == "missing":
        await fleet.execute("DELETE FROM rider_locations WHERE rider_id=:r", r=rider)
    elif state == "disabled":
        await fleet.execute("UPDATE actors SET enabled=false WHERE id=:r", r=rider)
    elif state == "future":
        await fleet.execute(
            "UPDATE dispatch_wakeups SET due_at='infinity' WHERE rider_id=:r", r=rider
        )
    async with fleet.db.begin() as conn:
        await dispatch.wake_waiters(conn, enable_eval=state != "scope", enable_surge_wakeups=True)
    assert not await due(fleet)
    remaining = await fleet.value(
        "SELECT count(*) FROM dispatch_wakeups WHERE rider_id=:r", r=rider
    )
    assert remaining == int(state in ("future", "scope"))


@pytest.mark.parametrize("fleet", [(1, 1)], indirect=True)
async def test_real_supply_cannot_advance_evaluation_job(fleet: Fleet) -> None:
    from uuid import uuid4

    order = await fleet.ready()
    await waiting(fleet, [order])
    await fleet.execute("DELETE FROM dispatch_wakeups WHERE rider_id=:r", r=fleet.riders[0])
    real = uuid4()
    try:
        await fleet.execute(
            """
            WITH created AS (
                INSERT INTO actors (id,role,username,password_hash,rider_capacity)
                VALUES (:id,'rider',:name,'unused',1) RETURNING id
            )
            INSERT INTO rider_locations (rider_id,position)
            SELECT created.id, o.pickup FROM created, orders o WHERE o.id=:o
        """,
            id=real,
            name=real.hex,
            o=order,
        )
        await fleet.execute("UPDATE dispatch_wakeups SET due_at=now() WHERE rider_id=:r", r=real)
        await wake(fleet)
        assert not await due(fleet)
    finally:
        await fleet.execute("DELETE FROM actors WHERE id=:id", id=real)


async def test_worker_applies_surge_budget_and_restores_outer_timeout(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    order = await fleet.ready()
    await waiting(fleet, [order])
    # Record the active limit from inside the optional statement. A fallback
    # rolls the setting back, so this also checks the successful worker path.
    monkeypatch.setattr(
        dispatch,
        "SURGE_WAKE",
        text(
            "SELECT set_config('tomato.observed_limit',current_setting('statement_timeout'),true)"
        ),
    )
    async with fleet.db.begin() as conn:
        await dispatch.limits(conn)
        await dispatch.wake_waiters(conn, enable_eval=True, enable_surge_wakeups=True)
        assert (
            await conn.scalar(text("SELECT current_setting('tomato.observed_limit',true)"))
            == "50ms"
        )
        assert await conn.scalar(text("SHOW statement_timeout")) == "2s"


@pytest.mark.parametrize("fleet", [(1, 1)], indirect=True)
@pytest.mark.parametrize("fault", ["pg_sleep(0.25)", "1/0"])
async def test_savepoint_restores_signal_timeout_and_probe(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    from tomato.worker import take_job

    order = await fleet.ready()
    await waiting(fleet, [order])
    monkeypatch.setattr(
        dispatch,
        "SURGE_WAKE",
        text(f"""
        WITH consumed AS (DELETE FROM dispatch_wakeups WHERE rider_id=:id RETURNING rider_id)
        SELECT {fault} FROM consumed
    """).bindparams(id=fleet.riders[0]),
    )
    async with fleet.db.begin() as conn:
        await dispatch.limits(conn)
        probe = await conn.scalar(
            text("INSERT INTO dispatch_jobs(kind) VALUES ('test_probe') RETURNING id")
        )
        assert await take_job(conn, "test_probe") == probe
        await dispatch.wake_waiters(conn, enable_eval=True, enable_surge_wakeups=True)
        assert await conn.scalar(text("SHOW statement_timeout")) == "2s"
    assert await due(fleet) == {order}
    assert not await fleet.value("SELECT 1 FROM dispatch_jobs WHERE id=:id", id=probe)


@pytest.mark.parametrize("fleet", [(1, 20)], indirect=True)
async def test_bounded_sample_and_retry_fields(fleet: Fleet) -> None:
    orders = [await fleet.ready() for _ in range(13)]
    await waiting(fleet, orders)
    await fleet.execute("UPDATE dispatch_jobs SET failed_at=now() WHERE order_id=:id", id=orders[0])
    await fleet.execute(
        "UPDATE dispatch_jobs SET wait_reason='ERROR' WHERE order_id=:id", id=orders[1]
    )
    await fleet.execute(
        "UPDATE dispatch_jobs SET wait_reason='CONTENTION' WHERE order_id=:id", id=orders[2]
    )
    await fleet.execute(
        "UPDATE dispatch_jobs SET wait_reason=NULL WHERE order_id=:id", id=orders[3]
    )
    await apply_surge_policy(fleet)
    assert await due(fleet) == set(orders[4:12])
    assert await fleet.value(
        """
        SELECT bool_and(attempts=0 AND supply_waits=0 AND wait_reason='NO_SUPPLY')
        FROM dispatch_jobs WHERE order_id=ANY(:ids)
    """,
        ids=orders[4:],
    )


@pytest.mark.parametrize("fleet", [(21, 1)], indirect=True)
async def test_twenty_signal_and_job_caps_with_distant_pickups(fleet: Fleet) -> None:
    orders = []
    for i, rider in enumerate(fleet.riders):
        lat = 18.52 + i * 0.1
        await position(fleet, rider, lat)
        kitchen = await pickup(fleet, lat)
        orders.append(await kitchen.ready())
    await waiting(fleet, orders)
    await wake(fleet)
    assert len(await due(fleet)) == 20
    assert (
        await fleet.value(
            "SELECT count(*) FROM dispatch_wakeups WHERE rider_id=ANY(:ids)", ids=fleet.riders
        )
        == 1
    )
    await wake(fleet)
    assert await due(fleet) == set(orders)


async def test_no_signal_skips_the_optional_query(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await fleet.execute("DELETE FROM dispatch_wakeups WHERE rider_id=ANY(:ids)", ids=fleet.riders)
    monkeypatch.setattr(dispatch, "SURGE_WAKE", text("SELECT 1/0"))
    await wake(fleet)
    assert "Surge wakeup failed" not in caplog.text


async def test_ordinary_batch_stays_bounded_after_queue_growth(fleet: Fleet) -> None:
    orders = [await fleet.ready() for _ in range(3)]
    await waiting(fleet, orders)
    async with fleet.db.begin() as conn:
        # The managed runtime intentionally puts pg_temp last. Only this
        # transaction should resolve unqualified names to the private copies.
        await conn.execute(text("SET LOCAL search_path=pg_temp,public,extensions"))
        # Stale one-row statistics can make a nested loop revisit the locking
        # subquery for each UPDATE target. Only change stats on a private copy.
        await conn.execute(
            text("""
            CREATE TEMP TABLE dispatch_jobs ON COMMIT DROP AS
            SELECT * FROM public.dispatch_jobs WHERE order_id=:first
        """),
            {"first": orders[0]},
        )
        await conn.execute(text("ANALYZE pg_temp.dispatch_jobs"))
        await conn.execute(
            text("""
            INSERT INTO pg_temp.dispatch_jobs
            SELECT * FROM public.dispatch_jobs WHERE order_id=ANY(:rest) ORDER BY id
        """),
            {"rest": orders[1:]},
        )
        await dispatch.wake_waiters(conn, enable_eval=True)
        advanced = await conn.scalars(
            text("""
            SELECT order_id FROM pg_temp.dispatch_jobs
            WHERE run_at<=statement_timestamp() ORDER BY id
        """)
        )
        assert list(advanced) == orders[:2]


@pytest.mark.parametrize("fleet", [(21, 1)], indirect=True)
async def test_signal_batch_stays_bounded_after_queue_growth(fleet: Fleet) -> None:
    async with fleet.db.begin() as conn:
        await conn.execute(text("SET LOCAL search_path=pg_temp,public,extensions"))
        # Give the DELETE the same one-row estimate as a recently idle queue.
        await conn.execute(
            text("""
            CREATE TEMP TABLE dispatch_wakeups ON COMMIT DROP AS
            SELECT * FROM public.dispatch_wakeups WHERE rider_id=:first
        """),
            {"first": fleet.riders[0]},
        )
        await conn.execute(text("ANALYZE pg_temp.dispatch_wakeups"))
        await conn.execute(
            text("""
            INSERT INTO pg_temp.dispatch_wakeups
            SELECT * FROM public.dispatch_wakeups WHERE rider_id=ANY(:rest) ORDER BY rider_id
        """),
            {"rest": fleet.riders[1:]},
        )
        await conn.execute(text("UPDATE pg_temp.dispatch_wakeups SET due_at=now()"))
        await dispatch.wake_waiters(conn, enable_eval=True)
        left = await conn.scalars(text("SELECT rider_id FROM pg_temp.dispatch_wakeups"))
        assert list(left) == fleet.riders[20:]


@pytest.mark.parametrize("fleet", [(22, 1)], indirect=True)
async def test_unused_supply_skips_ranking_and_keeps_signal_cap(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await fleet.execute(
        "UPDATE dispatch_wakeups SET due_at=now() WHERE rider_id=ANY(:ids)", ids=fleet.riders
    )
    monkeypatch.setattr(dispatch, "SURGE_WAKE", text("SELECT 1/0"))
    async with fleet.db.begin() as lock:
        await lock.execute(
            text("SELECT 1 FROM dispatch_wakeups WHERE rider_id=:id FOR UPDATE"),
            {"id": fleet.riders[0]},
        )
        await wake(fleet)
        remaining = await lock.scalars(
            text(
                "SELECT rider_id FROM dispatch_wakeups WHERE rider_id=ANY(:ids) ORDER BY rider_id"
            ),
            {"ids": fleet.riders},
        )
        assert list(remaining) == [fleet.riders[0], fleet.riders[-1]]
    assert "Surge wakeup failed" not in caplog.text
