import asyncio
import os
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import RowMapping, text
from sqlalchemy.ext.asyncio import AsyncConnection

from tests.fleet import Fleet
from tests.reservations import audit_reservations
from tomato import dispatch
from tomato.api import create_app
from tomato.offers import resolve
from tomato.worker import check_worker

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.integration,
    pytest.mark.skipif(os.environ.get("RUN_INTEGRATION") != "1", reason="requires PostGIS"),
    pytest.mark.parametrize("client", [True], indirect=True),
]


async def match(fleet: Fleet) -> None:
    assert await dispatch.match_once(fleet.db, enable_eval=True)


async def inbox(fleet: Fleet, rider: UUID) -> list[dict[str, str]]:
    result = await fleet.client.get(f"/api/riders/{rider}/offers", headers=fleet.auth(rider))
    assert result.status_code == 200 and result.headers["cache-control"] == "no-store"
    assert set(result.json()) == {"offers"}
    items: list[dict[str, str]] = result.json()["offers"]
    return items


async def accept(fleet: Fleet, rider: UUID, offer: str) -> Response:
    return await fleet.client.post(
        f"/api/riders/{rider}/offers/{offer}/accept", headers=fleet.auth(rider)
    )


async def due(fleet: Fleet, order: UUID) -> None:
    await fleet.execute("UPDATE dispatch_jobs SET run_at=now() WHERE order_id=:o", o=order)


async def test_owner_only_and_two_simultaneous_accepts(fleet: Fleet) -> None:
    order = await fleet.ready()
    first, second = fleet.riders
    assert not await dispatch.match_once(fleet.db, enable_eval=False)
    async with worker_process(fleet):
        item = await next_offer(fleet, first)
    offer = item["offer_id"]
    assert item == {"order_id": str(order), "offer_id": offer}
    assert await inbox(fleet, second) == []
    assert await fleet.value(
        """
        SELECT expires_at-offered_at BETWEEN interval '30 seconds' AND interval '30.1 seconds'
        FROM offers WHERE id=:id
    """,
        id=offer,
    )
    url = f"/api/riders/{first}/offers"
    for actor in (second, fleet.customer, fleet.restaurant):
        assert (await fleet.client.get(url, headers=fleet.auth(actor))).status_code == 403
        assert (
            await fleet.client.post(f"{url}/{offer}/accept", headers=fleet.auth(actor))
        ).status_code == 403
    assert (await accept(fleet, second, offer)).status_code == 403
    assert (await accept(fleet, first, str(uuid4()))).status_code == 403
    assert (await fleet.move(order, first, "PICKED_UP")).status_code == 403
    app = create_app()
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://other") as independent,
        asyncio.TaskGroup() as tasks,
    ):
        async with fleet.db.begin() as barrier:
            await barrier.execute(
                text("SELECT id FROM orders WHERE id=:o FOR UPDATE"), {"o": order}
            )
            left = tasks.create_task(accept(fleet, first, offer))
            right = tasks.create_task(accept(replace(fleet, client=independent), first, offer))
            await blocked(fleet, barrier, connections=2)
    responses = [left.result(), right.result()]
    await audit_reservations(fleet, completed=0, live=1)
    assert all(r.status_code == 200 and r.json() == item for r in responses)
    assert await inbox(fleet, first) == []
    assert (
        await fleet.value(
            """
        SELECT count(*) FROM order_events WHERE order_id=:o AND kind='ASSIGNED'
    """,
            o=order,
        )
        == 1
    )
    assert await fleet.value(
        """
        SELECT state='ASSIGNED' AND accepted_at<expires_at FROM offers WHERE id=:id
    """,
        id=offer,
    )
    assert (await fleet.move(order, first, "PICKED_UP")).status_code == 200
    assert (await fleet.move(order, first, "DELIVERED")).status_code == 200
    assert (await accept(fleet, first, offer)).status_code == 409
    assert await fleet.value("SELECT state FROM offers WHERE id=:id", id=offer) == "COMPLETED"
    await audit_reservations(fleet, completed=1)


@pytest.mark.parametrize("fleet", [(1, 1)], indirect=True)
async def test_last_slot_wait_and_delivery_wakeup(fleet: Fleet) -> None:
    rider = fleet.riders[0]
    first, second = await fleet.ready(), await fleet.ready()
    await asyncio.gather(match(fleet), match(fleet))
    items = await inbox(fleet, rider)
    assert len(items) == 1 and items[0]["order_id"] in {str(first), str(second)}
    winner = UUID(items[0]["order_id"])
    waiting = second if winner == first else first
    assert await fleet.value(
        """
        SELECT attempts=0 AND supply_waits=1 AND wait_reason='NO_SUPPLY'
            AND run_at>ready_at FROM dispatch_jobs j JOIN orders o ON j.order_id=o.id
        WHERE j.order_id=:o
    """,
        o=waiting,
    )
    assert (await accept(fleet, rider, items[0]["offer_id"])).status_code == 200
    assert (await fleet.move(winner, rider, "PICKED_UP")).status_code == 200
    for _ in range(6):
        await due(fleet, waiting)
        await match(fleet)
    assert await fleet.value(
        """
        SELECT attempts=0 AND supply_waits=7 AND failed_at IS NULL
        FROM dispatch_jobs WHERE order_id=:o
    """,
        o=waiting,
    )
    await fleet.execute("DELETE FROM dispatch_wakeups WHERE rider_id=:r", r=rider)
    assert (await fleet.move(winner, rider, "DELIVERED")).status_code == 200
    await fleet.execute("UPDATE dispatch_wakeups SET due_at=now() WHERE rider_id=:r", r=rider)
    async with fleet.db.begin() as conn:
        await dispatch.wake_waiters(conn, enable_eval=True)
    await match(fleet)
    assert (await inbox(fleet, rider))[0]["order_id"] == str(waiting)


async def test_two_riders_wake_distinct_orders_and_skip_locked_jobs(fleet: Fleet) -> None:
    orders = [await fleet.ready() for _ in range(4)]
    # Only a wakeup should make these jobs due, regardless of wall-clock advances.
    await fleet.execute(
        """
        UPDATE dispatch_jobs SET run_at='infinity', wait_reason='NO_SUPPLY'
        WHERE order_id=ANY(:orders)
        """,
        orders=orders,
    )
    await fleet.execute(
        "UPDATE dispatch_wakeups SET due_at=now() WHERE rider_id=ANY(:ids)", ids=fleet.riders
    )
    async with fleet.db.begin() as blocker:
        await blocker.execute(
            text("SELECT id FROM dispatch_jobs WHERE order_id=:id FOR UPDATE"), {"id": orders[0]}
        )
        async with fleet.db.begin() as conn:
            assert (
                await conn.scalar(
                    text("""
                SELECT count(*) FROM dispatch_wakeups JOIN rider_slots USING (rider_id)
                WHERE due_at<=statement_timestamp()
            """)
                )
                == 2
            )
            await dispatch.wake_waiters(conn, enable_eval=True)
        assert (
            await fleet.value(
                """
            SELECT array_agg(order_id ORDER BY id) FROM dispatch_jobs
            WHERE order_id=ANY(:orders) AND run_at<=clock_timestamp()
            """,
                orders=orders,
            )
            == orders[1:3]
        )


@pytest.mark.parametrize("pickup_eta", [False, True])
async def test_untried_rider_has_priority_even_after_cooldown(
    fleet: Fleet, pickup_eta: bool
) -> None:
    first, second = fleet.riders
    assert (await fleet.ping(second, lat=18.5205)).status_code == 200
    order = await fleet.ready()
    assert await dispatch.match_once(fleet.db, enable_eval=True, enable_pickup_eta=pickup_eta)
    old = (await inbox(fleet, first))[0]["offer_id"]
    await fleet.execute("UPDATE offers SET expires_at=now() WHERE id=:id", id=old)
    await dispatch.sweep(fleet.db, enable_eval=True)
    await fleet.execute(
        "UPDATE offers SET released_at=now()-interval '6 seconds' WHERE id=:id", id=old
    )
    assert await dispatch.match_once(fleet.db, enable_eval=True, enable_pickup_eta=pickup_eta)
    assert (await inbox(fleet, second))[0]["order_id"] == str(order)


async def test_expiry_racing_accept_and_old_sweep_after_reassignment(fleet: Fleet) -> None:
    order = await fleet.ready()
    first, second = fleet.riders
    await match(fleet)
    old = (await inbox(fleet, first))[0]["offer_id"]
    await fleet.execute("UPDATE offers SET expires_at=now() WHERE id=:id", id=old)
    assert await inbox(fleet, first) == []
    late, _ = await asyncio.gather(
        accept(fleet, first, old), dispatch.sweep(fleet.db, enable_eval=True)
    )
    assert late.status_code == 409
    assert await fleet.value("SELECT state FROM offers WHERE id=:id", id=old) == "EXPIRED"
    await match(fleet)
    new = (await inbox(fleet, second))[0]["offer_id"]
    async with fleet.db.begin() as conn:
        await resolve(conn, UUID(old))
    assert (await accept(fleet, first, old)).status_code == 409
    assert (await accept(fleet, second, new)).status_code == 200
    assert await fleet.value(
        """
        SELECT array_agg(kind ORDER BY version) FROM order_events
        WHERE order_id=:o AND kind IN ('OFFERED', 'OFFER_EXPIRED', 'ASSIGNED')
        """,
        o=order,
    ) == ["OFFERED", "OFFER_EXPIRED", "OFFERED", "ASSIGNED"]
    assert (
        await fleet.value(
            """
        SELECT count(*) FROM offers WHERE order_id=:o AND released_at IS NULL
    """,
            o=order,
        )
        == 1
    )
    assert (
        await fleet.value(
            """
        SELECT count(*) FROM dispatch_jobs WHERE order_id=:o
    """,
            o=order,
        )
        == 0
    )


async def test_waiting_for_order_lock_does_not_extend_expiry(fleet: Fleet) -> None:
    order = await fleet.ready()
    rider = fleet.riders[0]
    await match(fleet)
    offer = (await inbox(fleet, rider))[0]["offer_id"]
    async with fleet.db.begin() as conn:
        await conn.execute(text("SELECT id FROM orders WHERE id=:o FOR UPDATE"), {"o": order})
        task = asyncio.create_task(accept(fleet, rider, offer))
        try:
            await blocked(fleet, conn, connections=1)
            await conn.execute(
                text("UPDATE offers SET expires_at=clock_timestamp() WHERE id=:id"), {"id": offer}
            )
        except BaseException:
            task.cancel()
            raise
    assert (await task).status_code == 409
    assert await fleet.value("SELECT state FROM offers WHERE id=:id", id=offer) == "EXPIRED"


@pytest.mark.parametrize("by_sweep", [False, True])
async def test_offline_pending_rematches_but_assigned_stays(fleet: Fleet, by_sweep: bool) -> None:
    await fleet.ready()
    first, second = fleet.riders
    await match(fleet)
    offer = (await inbox(fleet, first))[0]["offer_id"]
    stale = "UPDATE rider_locations SET received_at=now()-interval '61 seconds' WHERE rider_id=:r"
    await fleet.execute(stale, r=first)
    assert await inbox(fleet, first) == []
    if by_sweep:
        await dispatch.sweep(fleet.db, enable_eval=True)
    assert (await accept(fleet, first, offer)).status_code == 409
    assert await fleet.value("SELECT state FROM offers WHERE id=:id", id=offer) == "REVOKED"
    await match(fleet)
    new = (await inbox(fleet, second))[0]["offer_id"]
    assert (await accept(fleet, second, new)).status_code == 200
    await fleet.execute(stale, r=second)
    await dispatch.sweep(fleet.db, enable_eval=True)
    assert await fleet.value("SELECT state FROM offers WHERE id=:id", id=new) == "ASSIGNED"


@pytest.mark.parametrize("fleet", [(1, 2)], indirect=True)
async def test_two_slots_pending_assigned_and_cancelled(fleet: Fleet) -> None:
    rider = fleet.riders[0]
    first, second, third = [await fleet.ready() for _ in range(3)]
    await match(fleet)
    accepted = (await inbox(fleet, rider))[0]["offer_id"]
    assert (await accept(fleet, rider, accepted)).status_code == 200
    await match(fleet)
    await match(fleet)
    assert await fleet.value(
        """
        SELECT array_agg(slot_no ORDER BY slot_no) FROM offers
        WHERE rider_id=:r AND released_at IS NULL
    """,
        r=rider,
    ) == [1, 2]
    pending = (await inbox(fleet, rider))[0]
    assert pending["order_id"] == str(second)
    for order in (first, second):
        assert (
            await fleet.move(order, fleet.restaurant, "CANCELLED", reason="Closed")
        ).status_code == 200
    assert (await accept(fleet, rider, pending["offer_id"])).status_code == 409
    await due(fleet, third)
    await match(fleet)
    assert await fleet.value("SELECT slot_no FROM offers WHERE order_id=:o", o=third) == 1


@pytest.mark.parametrize("fleet", [(1, 1)], indirect=True)
async def test_retry_timed_out_rider_only_after_cooldown(fleet: Fleet) -> None:
    order = await fleet.ready()
    rider = fleet.riders[0]
    await match(fleet)
    old = (await inbox(fleet, rider))[0]["offer_id"]
    await fleet.execute("UPDATE offers SET expires_at=now() WHERE id=:id", id=old)
    await dispatch.sweep(fleet.db, enable_eval=True)
    await match(fleet)
    assert await inbox(fleet, rider) == []
    await fleet.execute(
        "UPDATE offers SET released_at=now()-interval '5 seconds' WHERE id=:id", id=old
    )
    await due(fleet, order)
    await match(fleet)
    new = (await inbox(fleet, rider))[0]["offer_id"]
    assert new != old
    assert await fleet.value("SELECT attempt_round FROM offers WHERE id=:id", id=new) == 2


async def test_cancelled_or_already_offered_job_is_discarded(fleet: Fleet) -> None:
    cancelled = await fleet.ready()
    assert (
        await fleet.move(cancelled, fleet.restaurant, "CANCELLED", reason="Closed")
    ).status_code == 200
    await match(fleet)
    order = await fleet.ready()
    await match(fleet)
    await fleet.execute("INSERT INTO dispatch_jobs(kind,order_id) VALUES ('match',:o)", o=order)
    await match(fleet)
    assert not await dispatch.match_once(fleet.db, enable_eval=True)
    assert await fleet.value("SELECT count(*) FROM offers WHERE order_id=:o", o=order) == 1
    assert await fleet.value("SELECT count(*) FROM offers WHERE order_id=:o", o=cancelled) == 0


async def test_claim_rollback_and_repeated_failure_quarantine(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    order = await fleet.ready()
    job = await fleet.value("SELECT id FROM dispatch_jobs WHERE order_id=:o", o=order)
    entered = asyncio.Event()
    reserve = dispatch.reserve

    async def interrupted(conn: AsyncConnection, job: RowMapping) -> None:
        await reserve(conn, job)
        entered.set()
        await asyncio.Event().wait()

    async def fault(conn: AsyncConnection, job: RowMapping) -> None:
        await reserve(conn, job)
        await conn.execute(text("SELECT 1/0"))

    with monkeypatch.context() as patch:
        patch.setattr(dispatch, "reserve", interrupted)
        task = asyncio.create_task(match(fleet))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            assert not await dispatch.match_once(fleet.db, enable_eval=True)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert await fleet.value("SELECT attempts FROM dispatch_jobs WHERE id=:id", id=job) == 0
        patch.setattr(dispatch, "reserve", fault)
        for attempt in range(1, 6):
            await due(fleet, order)
            await match(fleet)
            assert (
                await fleet.value("SELECT attempts FROM dispatch_jobs WHERE id=:id", id=job)
                == attempt
            )
            assert await fleet.value("SELECT count(*) FROM offers WHERE order_id=:o", o=order) == 0
    assert await fleet.value("SELECT failed_at IS NOT NULL FROM dispatch_jobs WHERE id=:id", id=job)
    stranded = await fleet.ready()
    await fleet.execute("DELETE FROM dispatch_jobs WHERE order_id=:o", o=stranded)
    async with fleet.db.begin() as conn:
        await dispatch.reconcile(conn, enable_eval=True)
    await match(fleet)
    assert not await dispatch.match_once(fleet.db, enable_eval=True)
    assert await fleet.value("SELECT count(*) FROM offers WHERE order_id=:o", o=stranded) == 1
    assert await fleet.value("SELECT count(*) FROM offers WHERE order_id=:o", o=order) == 0


async def test_process_loss_while_claimed_and_restart(fleet: Fleet) -> None:
    order = await fleet.ready()
    first = fleet.riders[0]
    async with fleet.db.begin() as conn:
        await conn.execute(text("SELECT id FROM actors WHERE id=:id FOR UPDATE"), {"id": first})
        worker = await asyncio.create_subprocess_exec(sys.executable, "-m", "tomato.worker")
        try:
            await blocked(fleet, conn, connections=1)
        finally:
            worker.kill()
            await worker.wait()
    assert await fleet.value("SELECT count(*) FROM dispatch_jobs WHERE order_id=:o", o=order) == 1
    assert await fleet.value("SELECT count(*) FROM offers WHERE order_id=:o", o=order) == 0
    async with worker_process(fleet):
        item = await next_offer(fleet, first)
        assert item["order_id"] == str(order)
        await check_worker(fleet.db)
    assert (
        await fleet.value(
            "SELECT count(*) FROM order_events WHERE order_id=:o AND kind='OFFERED'", o=order
        )
        == 1
    )
    assert await fleet.value("SELECT count(*) FROM offers WHERE order_id=:o", o=order) == 1
    assert (await fleet.move(order, fleet.restaurant, "CANCELLED", reason="Closed")).is_success
    await audit_reservations(fleet, completed=0)


async def test_lock_timeout_defers_without_using_failure_budget(fleet: Fleet) -> None:
    order = await fleet.ready()
    first, second = fleet.riders
    async with fleet.db.begin() as blocker:
        await blocker.execute(text("SELECT id FROM actors WHERE id=:id FOR UPDATE"), {"id": first})
        await match(fleet)
        assert await fleet.value(
            """
            SELECT wait_reason='CONTENTION' AND attempts=0 AND supply_waits=0
            FROM dispatch_jobs WHERE order_id=:o
            """,
            o=order,
        )
    assert await inbox(fleet, second) == []
    await due(fleet, order)
    await match(fleet)
    assert (await inbox(fleet, first))[0]["order_id"] == str(order)


@pytest.mark.parametrize("pickup_eta", [False, True])
async def test_evaluation_order_skips_closer_real_rider(fleet: Fleet, pickup_eta: bool) -> None:
    order = await fleet.ready()
    for rider in fleet.riders:
        assert (await fleet.ping(rider, lat=18.5205)).status_code == 200
    real = uuid4()
    try:
        await fleet.execute(
            """
            WITH driver AS (
                INSERT INTO actors (id, role, username, password_hash, rider_capacity)
                VALUES (:id, 'rider', :name, 'unused', 1) RETURNING id
            )
            INSERT INTO rider_locations (rider_id, position)
            SELECT driver.id, o.pickup FROM driver, orders o WHERE o.id=:o
            """,
            id=real,
            name=real.hex,
            o=order,
        )
        assert await dispatch.match_once(fleet.db, enable_eval=True, enable_pickup_eta=pickup_eta)
        assert (await inbox(fleet, fleet.riders[0]))[0]["order_id"] == str(order)
    finally:
        await fleet.execute("DELETE FROM orders WHERE id=:id", id=order)
        await fleet.execute("DELETE FROM actors WHERE id=:id", id=real)


@pytest.mark.parametrize("pickup_eta", [False, True])
async def test_rerank_after_rider_moves(fleet: Fleet, pickup_eta: bool) -> None:
    order = await fleet.ready()
    first, second = fleet.riders
    # Hold an out-of-range jump until a second ping confirms it during the lock wait.
    assert (await fleet.ping(first, lat=19.5)).status_code == 202
    await fleet.execute(
        "UPDATE rider_locations SET pending_at=now()-interval '5 seconds' WHERE rider_id=:r",
        r=first,
    )
    async with fleet.db.begin() as worker:
        await dispatch.limits(worker, enable_pickup_eta=pickup_eta)
        await worker.execute(text("SET LOCAL lock_timeout='8s'"))
        job = (
            (
                await worker.execute(
                    text("SELECT id, supply_waits FROM dispatch_jobs WHERE order_id=:o FOR UPDATE"),
                    {"o": order},
                )
            )
            .mappings()
            .one()
        )
        async with asyncio.TaskGroup() as tasks:
            async with fleet.db.begin() as blocker:
                lock = text("SELECT id FROM actors WHERE id=:r FOR UPDATE NOWAIT")
                await blocker.execute(lock, {"r": first})
                tasks.create_task(dispatch.reserve(worker, job))
                await blocked(fleet, blocker, connections=1)
                # A GPS ping must not wait for the profile lock.
                async with asyncio.timeout(5):
                    assert (await fleet.ping(first, lat=19.5)).status_code == 200
        # The first profile was released even though the job is still uncommitted.
        async with fleet.db.begin() as probe:
            await probe.execute(lock, {"r": first})
    assert await inbox(fleet, first) == []
    assert len(await inbox(fleet, second)) == 1


@asynccontextmanager
async def worker_process(fleet: Fleet) -> AsyncIterator[str]:
    name = f"dispatch-{uuid4().hex}"
    worker = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "tomato.worker", env=os.environ | {"PGAPPNAME": name}
    )
    try:
        async with asyncio.timeout(15):
            while not await fleet.value(
                "SELECT EXISTS(SELECT FROM pg_stat_activity WHERE application_name=:n)", n=name
            ):
                assert worker.returncode is None
                await asyncio.sleep(0.02)
        yield name
        assert worker.returncode is None
    finally:
        if worker.returncode is None:
            worker.terminate()
        try:
            await asyncio.wait_for(worker.wait(), 5)
        except TimeoutError:
            worker.kill()
            await worker.wait()


async def blocked(
    fleet: Fleet, owner: AsyncConnection, *, connections: int, workers: tuple[str, ...] = ()
) -> None:
    """A second row waiter can queue behind the first waiter, forming a lock chain."""
    holder = await owner.scalar(text("SELECT pg_backend_pid()"))
    async with asyncio.timeout(12):
        while True:
            # Read through a separate transaction for a fresh activity snapshot.
            async with fleet.db.connect() as observer:
                rows = await observer.execute(
                    text("""
                        WITH RECURSIVE chain(pid) AS (
                            SELECT CAST(:holder AS integer)
                            UNION
                            SELECT a.pid FROM pg_stat_activity a JOIN chain c
                            ON c.pid=ANY(pg_blocking_pids(a.pid))
                        )
                        SELECT a.application_name FROM chain c JOIN pg_stat_activity a USING(pid)
                        WHERE c.pid<>:holder
                    """),
                    {"holder": holder},
                )
                waiters = [row.application_name for row in rows]
            if len(waiters) >= connections and set(workers) <= set(waiters):
                return
            await asyncio.sleep(0.01)


async def next_offer(fleet: Fleet, rider: UUID) -> dict[str, str]:
    async with asyncio.timeout(15):
        while True:
            items = await inbox(fleet, rider)
            if items:
                assert len(items) == 1
                return items[0]
            await asyncio.sleep(0.05)


@pytest.mark.parametrize("fleet", [(1, 1)], indirect=True)
async def test_workers_race_for_one_slot_and_drain(fleet: Fleet) -> None:
    rider = fleet.riders[0]
    async with worker_process(fleet) as one, worker_process(fleet) as two:
        async with fleet.db.begin() as barrier:
            await barrier.execute(
                text("SELECT id FROM actors WHERE id=:r FOR NO KEY UPDATE"), {"r": rider}
            )
            orders = {await fleet.ready(), await fleet.ready()}
            await blocked(fleet, barrier, connections=2, workers=(one, two))
        item = await next_offer(fleet, rider)
        first = UUID(item["order_id"])
        assert first in orders
        (second,) = orders - {first}
        async with asyncio.timeout(10):
            while True:
                if await fleet.value(
                    """SELECT wait_reason='NO_SUPPLY' AND supply_waits>0 AND attempts=0
                   FROM dispatch_jobs WHERE order_id=:o AND failed_at IS NULL""",
                    o=second,
                ):
                    break
                await asyncio.sleep(0.05)
        await audit_reservations(fleet, completed=0, live=1)
        for order in (first, second):
            if order == second:
                item = await next_offer(fleet, rider)
            assert item["order_id"] == str(order)
            assert (await accept(fleet, rider, item["offer_id"])).json() == item
            assert (await fleet.move(order, rider, "PICKED_UP")).status_code == 200
            assert (await fleet.move(order, rider, "DELIVERED")).status_code == 200
            assert await fleet.value(
                """SELECT array_agg(kind ORDER BY version) FROM order_events
                   WHERE order_id=:o AND kind IN ('OFFERED','ASSIGNED','DELIVERED')""",
                o=order,
            ) == ["OFFERED", "ASSIGNED", "DELIVERED"]
    await audit_reservations(fleet, completed=2)


@pytest.mark.parametrize("accept_first", [True, False])
async def test_worker_expiry_overlaps_acceptance(fleet: Fleet, accept_first: bool) -> None:
    first, second = fleet.riders
    async with worker_process(fleet) as worker:
        order = await fleet.ready()
        item = await next_offer(fleet, first)
        offer = item["offer_id"]
        if accept_first:
            # Keep a successful resolution uncommitted past the deadline. The sweeper
            # must see the old PENDING row and block before the assignment commits.
            await fleet.execute(
                "UPDATE offers SET expires_at=clock_timestamp()+interval '1 second' WHERE id=:i",
                i=offer,
            )
            async with fleet.db.begin() as tx:
                assert await resolve(tx, UUID(offer), caller=first)
                await blocked(fleet, tx, connections=1, workers=(worker,))
            assert (await accept(fleet, first, offer)).json() == item
            rider = first
        else:
            async with asyncio.TaskGroup() as tasks:
                async with fleet.db.begin() as tx:
                    await tx.execute(
                        text("SELECT id FROM orders WHERE id=:o FOR UPDATE"), {"o": order}
                    )
                    late = tasks.create_task(accept(fleet, first, offer))
                    await blocked(fleet, tx, connections=1)
                    # The sweep must see the deadline on its independent connection.
                    await fleet.execute(
                        "UPDATE offers SET expires_at=clock_timestamp() WHERE id=:i", i=offer
                    )
                    await blocked(fleet, tx, connections=2, workers=(worker,))
            assert late.result().status_code == 409
            new = await next_offer(fleet, second)
            assert new["order_id"] == str(order)
            assert (await accept(fleet, second, new["offer_id"])).json() == new
            assert (await accept(fleet, first, offer)).status_code == 409
            rider = second
        assert await fleet.value(
            """SELECT array_agg(state ORDER BY offered_at) FROM offers WHERE order_id=:o""", o=order
        ) == (["ASSIGNED"] if accept_first else ["EXPIRED", "ASSIGNED"])
        assert (
            await fleet.value(
                "SELECT count(*) FROM order_events WHERE order_id=:o AND kind='ASSIGNED'", o=order
            )
            == 1
        )
        await audit_reservations(fleet, completed=0, live=1)
        for stage in ("PICKED_UP", "DELIVERED"):
            assert (await fleet.move(order, rider, stage)).status_code == 200
    await audit_reservations(fleet, completed=1)


async def test_history_audit_catches_released_overlap(fleet: Fleet) -> None:
    order = await fleet.ready()
    # Two adjacent historical reservations may reuse a slot at the release instant.
    await fleet.execute(
        """
        INSERT INTO offers(order_id,rider_id,slot_no,state,offered_at,released_at)
        SELECT :o,:r,1,'REVOKED',now()-n*interval '1 second', now()-(n-1)*interval '1 second'
        FROM generate_series(1,2) n
        """,
        o=order,
        r=fleet.riders[0],
    )
    await audit_reservations(fleet, completed=0)
    await fleet.execute(
        """UPDATE offers SET released_at=released_at+interval '1 millisecond'
           WHERE id=(SELECT id FROM offers WHERE order_id=:o ORDER BY offered_at LIMIT 1)""",
        o=order,
    )
    with pytest.raises(AssertionError, match="order_overlaps.*1.*slot_overlaps.*1"):
        await audit_reservations(fleet, completed=0)


async def test_revocation_is_checked_on_every_hot_path(fleet: Fleet) -> None:
    order = await fleet.ready()
    await match(fleet)
    rider = fleet.riders[0]
    (offer,) = await inbox(fleet, rider)
    await fleet.execute(
        "UPDATE actors SET enabled=false WHERE id=ANY(:ids)",
        ids=[rider, fleet.restaurant, fleet.customer],
    )
    path = f"/api/riders/{rider}/offers"
    assert (await fleet.client.get(path, headers=fleet.auth(rider))).status_code == 401
    assert (await accept(fleet, rider, offer["offer_id"])).status_code == 401
    assert (
        await fleet.move(order, fleet.restaurant, "CANCELLED", reason="closed")
    ).status_code == 401
    response = await fleet.client.post(
        "/api/orders",
        headers={**fleet.auth(fleet.customer), "Idempotency-Key": "revoked"},
        json={
            "restaurant_id": str(fleet.restaurant),
            "delivery": {"lat": 18, "lng": 74},
            "total": 1,
        },
    )
    assert response.status_code == 401
    assert await fleet.value("SELECT state='PENDING' FROM offers WHERE order_id=:o", o=order)
    assert (
        await fleet.value("SELECT count(*) FROM orders WHERE customer_id=:c", c=fleet.customer) == 1
    )
