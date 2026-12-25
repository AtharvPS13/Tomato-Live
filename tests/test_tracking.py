import asyncio
import json
import os
import time
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import RowMapping, text
from sqlalchemy.exc import SQLAlchemyError

from tests.fleet import Fleet
from tomato import dispatch, tracking
from tomato.config import Settings
from tomato.db import create_engine
from tomato.tracking_hub import MAX_REPLAY, Read, TrackingHub

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.integration,
    pytest.mark.skipif(os.environ.get("RUN_INTEGRATION") != "1", reason="requires PostGIS"),
    pytest.mark.parametrize("client", [True], indirect=True),
]


@pytest.fixture
async def hub(fleet: Fleet) -> AsyncIterator[TrackingHub]:
    settings = Settings(enable_eval=True)
    engine = create_engine(settings, pool_size=2, tracking=True)
    hub = TrackingHub(engine, settings)
    try:
        async with hub.running():
            yield hub
    finally:
        await engine.dispose()


def latest(chunk: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(chunk.rsplit("data: ", 1)[1])
    return data


async def assign(fleet: Fleet, order: UUID) -> None:
    assert await dispatch.match_once(fleet.db, enable_eval=True)
    rider = fleet.riders[0]
    url = f"/api/riders/{rider}/offers"
    items = (await fleet.client.get(url, headers=fleet.auth(rider))).json()["offers"]
    assert items[0]["order_id"] == str(order)
    reply = await fleet.client.post(
        f"{url}/{items[0]['offer_id']}/accept", headers=fleet.auth(rider)
    )
    assert reply.status_code == 200


async def test_owner_and_terminal_replay(fleet: Fleet) -> None:
    order = await fleet.ready()
    await assign(fleet, order)
    url = f"/api/orders/{order}/track"
    assert (await fleet.client.get(url)).status_code == 401
    for actor in (fleet.restaurant, fleet.riders[0]):
        assert (await fleet.client.get(url, headers=fleet.auth(actor))).status_code == 403
    reply = await fleet.move(order, fleet.restaurant, "CANCELLED", reason="Out of stock")
    assert reply.status_code == 200
    auth = fleet.auth(fleet.customer)
    response = await fleet.client.get(url, headers=auth | {"Last-Event-ID": "5"})
    assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
    assert response.text.count("event: milestone") == 2
    assert "id: 6\n" in response.text and "id: 7\n" in response.text
    assert str(fleet.riders[0]) not in response.text and "actor_id" not in response.text
    state = latest(response.text)
    assert state["status"] == "CANCELLED" and not state["assigned"]
    assert state["location"] is state["location_revision"] is state["eta_minutes"] is None
    assert state["location_received_at"] is None
    again = await fleet.client.get(url, headers=auth | {"Last-Event-ID": "7"})
    assert again.text.startswith("event: snapshot") and "milestone" not in again.text
    for value in ("-1", "AA", "8", "9" * 64):
        reset = await fleet.client.get(url, headers=auth | {"Last-Event-ID": value})
        assert reset.text.startswith("id: 7\nevent: reset") and latest(reset.text) == state


async def test_cursor_gap_returns_reset(fleet: Fleet, hub: TrackingHub) -> None:
    order = await fleet.ready()
    await fleet.execute("DELETE FROM order_events WHERE order_id=:o AND version=2", o=order)
    row = await hub.read(order, fleet.customer, 1)
    assert row and "event: reset" in tracking.frames(row, 1, initial=True)
    await fleet.execute("UPDATE orders SET version=:n WHERE id=:o", n=MAX_REPLAY + 2, o=order)
    row = await hub.read(order, fleet.customer, 1)
    assert row and not row["events"] and "event: reset" in tracking.frames(row, 1, initial=True)


async def test_shared_batch_enforces_ownership(fleet: Fleet, hub: TrackingHub) -> None:
    order = await fleet.create_order()
    rows = await asyncio.gather(
        *(hub.read(order, fleet.customer if i % 2 else uuid4(), None) for i in range(120))
    )
    assert all((row is not None) == bool(i % 2) for i, row in enumerate(rows))
    assert rows[1] and tracking.snapshot(rows[1])["eta_reason"] == "AWAITING_PAYMENT"
    async with hub.subscribe(order) as signal:
        for _ in range(100):
            hub._notify(order)
        assert signal.is_set() and len(hub.watchers[order]) == 1
    assert not hub.watchers


async def test_tracking_session_limits_survive_checkout_and_reconnect(hub: TrackingHub) -> None:
    limits = text("""
        SELECT current_setting('lock_timeout'), current_setting('statement_timeout'),
               current_setting('transaction_read_only')
    """)
    for invalidated in (False, True, False):
        async with hub.db.connect() as conn:
            assert (await conn.execute(limits)).one() == ("250ms", "1s", "on")
            if invalidated:
                await conn.invalidate()


async def test_silent_staleness_and_recovery(
    fleet: Fleet, hub: TrackingHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    order = await fleet.ready()
    await assign(fleet, order)
    rider = fleet.riders[0]
    await fleet.execute(
        "UPDATE rider_locations SET received_at=now()-interval '59 seconds' WHERE rider_id=:r",
        r=rider,
    )
    monkeypatch.setattr(tracking, "RECHECK_SECONDS", 0.1)
    async with hub.subscribe(order) as signal, asyncio.timeout(8):
        row = await hub.read(order, fleet.customer, None)
        assert row is not None and not row["stale"]
        stream = tracking.changes(hub, signal, fleet.customer, row, None, int(time.time()) + 30)
        initial = latest(await anext(stream))
        assert initial["location"] and initial["eta_minutes"] > 0
        # No new pings or status changes. Freshness must still expire on the stream.
        stale = latest(await anext(stream))
        assert stale["gps_stale"] and stale["eta_reason"] == "STALE_GPS"
        assert stale["location"] is stale["eta_minutes"] is None
        assert stale["location_received_at"] == initial["location_received_at"]
        assert (await fleet.ping(rider, lat=18.529)).status_code == 200
        output = await anext(stream)
        assert "id: " not in output and "event: update" in output
        live = latest(output)
        assert not live["gps_stale"] and live["location_revision"] == row["revision"] + 1
        assert live["version"] == initial["version"]
        assert live["eta_minutes"] > initial["eta_minutes"]
        await stream.aclose()


async def test_stream_closes_on_deactivation_and_expiry(fleet: Fleet, hub: TrackingHub) -> None:
    order = await fleet.ready()
    row = await hub.read(order, fleet.customer, None)
    assert row is not None
    async with hub.subscribe(order) as signal, asyncio.timeout(6):
        expires = int(time.time()) + 2
        stream = tracking.changes(hub, signal, fleet.customer, row, None, expires)
        assert "event: snapshot" in await anext(stream)
        assert await anext(stream, None) is None
        stream = tracking.changes(hub, signal, fleet.customer, row, None, expires + 30)
        assert "event: snapshot" in await anext(stream)
        await fleet.execute("UPDATE actors SET enabled=false WHERE id=:id", id=fleet.customer)
        signal.set()
        assert await anext(stream, None) is None
    reply = await fleet.client.get(f"/api/orders/{order}/track", headers=fleet.auth(fleet.customer))
    assert reply.status_code == 401


async def test_committed_hints_only_and_no_pending_coordinates(
    fleet: Fleet, hub: TrackingHub
) -> None:
    order = await fleet.ready()
    assert await dispatch.match_once(fleet.db, enable_eval=True)
    pending = await hub.read(order, fleet.customer, None)
    assert pending is not None
    assert tracking.snapshot(pending)["eta_reason"] == "SEARCHING_FOR_RIDER"
    assert not pending["assigned"] and pending["lat"] is pending["received_at"] is None
    async with hub.subscribe(order) as signal, asyncio.timeout(6):
        # Wait for earlier dispatch notifications before testing the rollback.
        async with hub.subscribe(fleet.customer) as marker:
            await fleet.execute("SELECT pg_notify('order_tracking', :id)", id=str(fleet.customer))
            await marker.wait()
        signal.clear()
        async with fleet.db.connect() as tx:
            insert = text("""
                INSERT INTO order_events (order_id,version,kind) VALUES (:id,6,'ASSIGNED')
            """)
            await tx.execute(insert, {"id": order})
            await tx.rollback()
            # A committed marker establishes the listener is active.
            async with hub.subscribe(fleet.customer) as barrier:
                await fleet.execute(
                    "SELECT pg_notify('order_tracking', :id)", id=str(fleet.customer)
                )
                await barrier.wait()
            assert not signal.is_set()
            await tx.execute(insert, {"id": order})
            await tx.execute(text("UPDATE orders SET version=6 WHERE id=:id"), {"id": order})
            assert not signal.is_set()
            await tx.commit()
            await signal.wait()
        current = await hub.read(order, fleet.customer, 5)
        assert current and current["events"][0]["version"] == 6


async def test_eta_formula_speed_samples_and_original_target(fleet: Fleet) -> None:
    assert (
        await fleet.value("""
        WITH p AS (SELECT ST_SetSRID(ST_MakePoint(0,0),4326)::geography AS origin)
        SELECT travel_minutes(origin, ST_Project(origin,3000,pi()/2),
                              ST_Project(origin,1000,pi()/2),
                              false, NULL) FROM p
    """)
        == 17
    )
    order = await fleet.ready()
    await assign(fleet, order)
    rider = fleet.riders[0]
    target = "SELECT initial_eta_at FROM orders WHERE id=:o"
    first = await fleet.value(target, o=order)
    assert first is not None
    speed = "SELECT speed_kmh FROM rider_locations WHERE rider_id=:id"
    advance = "UPDATE rider_locations SET received_at=now()-interval '5 seconds' WHERE rider_id=:id"
    await fleet.execute(advance, id=rider)
    assert (await fleet.ping(rider, lat=18.52015)).status_code == 200
    observed = await fleet.value(speed, id=rider)
    assert isinstance(observed, float) and 15 < observed < 20
    await fleet.execute(advance, id=rider)
    assert (await fleet.ping(rider, lat=19)).status_code == 202
    assert await fleet.value(speed, id=rider) == observed
    assert (await fleet.move(order, rider, "PICKED_UP")).status_code == 200
    assert await fleet.value(target, o=order) == first


async def test_jump_preserves_location_eta_and_freshness_until_confirmed(
    fleet: Fleet, hub: TrackingHub
) -> None:
    order = await fleet.ready()
    await assign(fleet, order)
    rider = fleet.riders[0]
    await fleet.execute(
        "UPDATE rider_locations SET received_at=now()-interval '5 seconds' WHERE rider_id=:r",
        r=rider,
    )
    original = await hub.read(order, fleet.customer, None)
    assert original is not None
    suspect = await fleet.ping(rider, lat=19.0, sequence=1)
    assert suspect.status_code == 202
    assert suspect.json()["revision"] == original["revision"]
    assert (await fleet.ping(rider, lat=19.0, sequence=1)).status_code == 409
    assert await hub.read(order, fleet.customer, None) == original
    # Move the test clock forward without sleeping. Only a later, nearby fix counts.
    await fleet.execute(
        "UPDATE rider_locations SET pending_at=now()-interval '4 seconds' WHERE rider_id=:r",
        r=rider,
    )
    assert (await fleet.ping(rider, lat=19.0001, sequence=2)).status_code == 200
    new = await hub.read(order, fleet.customer, None)
    assert new and new["revision"] == original["revision"] + 1
    assert new["lat"] == 19.0001 and new["eta_minutes"] > original["eta_minutes"]
    assert new["received_at"] > original["received_at"]


async def test_blocked_history_does_not_block_snapshot_or_poison_next_read(
    fleet: Fleet, hub: TrackingHub
) -> None:
    order, other = await fleet.ready(), await fleet.create_order()
    async with fleet.db.begin() as blocker:
        await blocker.execute(text("LOCK TABLE order_events IN ACCESS EXCLUSIVE MODE"))
        async with asyncio.timeout(4):
            snapshot, replay = await asyncio.gather(
                hub.read(other, fleet.customer, None),
                hub.read(order, fleet.customer, 1),
                return_exceptions=True,
            )
            assert isinstance(replay, SQLAlchemyError)
            assert isinstance(snapshot, RowMapping) and snapshot["version"] == 1
            response = await fleet.client.get(
                f"/api/orders/{order}/track",
                headers=fleet.auth(fleet.customer) | {"Last-Event-ID": "1"},
            )
            assert response.status_code == 503
            assert response.json()["error"]["code"] == "SERVICE_UNAVAILABLE"
    recovered = await hub.read(order, fleet.customer, 1)
    assert recovered and len(recovered["events"]) == 3


async def test_expiry_interrupts_stuck_refresh(
    fleet: Fleet, hub: TrackingHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    order = await fleet.ready()
    row = await hub.read(order, fleet.customer, None)
    assert row is not None
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def stalled(*args: object) -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(hub, "read", stalled)
    async with hub.subscribe(order) as signal, asyncio.timeout(4):
        stream = tracking.changes(hub, signal, fleet.customer, row, None, int(time.time()) + 2)
        assert "snapshot" in await anext(stream)
        signal.set()
        assert await anext(stream, None) is None
        assert started.is_set() and cancelled.is_set()


async def test_stalled_batch_times_out_and_snapshot_reader_stays_live(
    fleet: Fleet, hub: TrackingHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    order = await fleet.ready()
    started = asyncio.Event()
    original = hub._fetch

    async def stuck_replay(batch: list[Read]) -> dict[int, RowMapping]:
        if batch[0].cursor is not None:
            started.set()
            await asyncio.Event().wait()
        return await original(batch)

    with monkeypatch.context() as patch:
        patch.setattr(hub, "_fetch", stuck_replay)
        async with asyncio.timeout(4):
            blocked = asyncio.create_task(hub.read(order, fleet.customer, 1))
            await started.wait()
            snapshot = await hub.read(order, fleet.customer, None)
            assert snapshot and not blocked.done()
            with pytest.raises(SQLAlchemyError):
                await blocked
    assert await hub.read(order, fleet.customer, 1) is not None


async def test_open_stream_retries_without_skipping_or_duplicating_milestones(
    fleet: Fleet, hub: TrackingHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    order = await fleet.create_order()
    row = await hub.read(order, fleet.customer, None)
    assert row is not None
    fetch = hub.read
    attempts: list[int | None] = []

    async def intermittent(oid: UUID, customer: UUID, cursor: int | None) -> RowMapping | None:
        attempts.append(cursor)
        if len(attempts) < 3:
            raise SQLAlchemyError("temporary timeout")
        return await fetch(oid, customer, cursor)

    monkeypatch.setattr(hub, "read", intermittent)
    async with hub.subscribe(order) as signal, asyncio.timeout(10):
        stream = tracking.changes(hub, signal, fleet.customer, row, None, int(time.time()) + 30)
        assert latest(await anext(stream))["version"] == 1
        await fleet.pay_and_prepare(order)
        signal.set()
        update = await anext(stream)
        assert attempts == [1, 1, 1]
        assert [line for line in update.splitlines() if line.startswith("id:")] == [
            "id: 2",
            "id: 3",
            "id: 4",
        ]
        assert latest(update)["status"] == "READY"
        await stream.aclose()


async def test_persistent_database_failure_closes_stream_after_bounded_retries(
    fleet: Fleet, hub: TrackingHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    order = await fleet.create_order()
    row = await hub.read(order, fleet.customer, None)
    assert row is not None
    failures = 0

    async def unavailable(*args: object) -> None:
        nonlocal failures
        failures += 1
        raise SQLAlchemyError("read unavailable")

    monkeypatch.setattr(hub, "read", unavailable)
    async with hub.subscribe(order) as signal, asyncio.timeout(4):
        stream = tracking.changes(hub, signal, fleet.customer, row, None, int(time.time()) + 30)
        assert "snapshot" in await anext(stream)
        signal.set()
        assert await anext(stream, None) is None
        assert failures == 3
