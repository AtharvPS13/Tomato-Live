"""One snapshot for two drops. Each customer must still see only their own data."""

import asyncio
import os
import time
from dataclasses import replace
from typing import Any
from uuid import UUID

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from tests.fleet import Fleet
from tests.test_dispatch import match
from tests.test_support import ask
from tests.test_tracking import assign, latest
from tomato import dispatch, tracking
from tomato.api import create_app
from tomato.config import Settings
from tomato.routes import CHOOSE
from tomato.tracking_hub import TrackingHub

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.integration,
    pytest.mark.skipif(os.environ.get("RUN_INTEGRATION") != "1", reason="requires PostGIS"),
    pytest.mark.parametrize("client", [True], indirect=True),
]


@pytest.fixture(autouse=True)
def enable_routes(auth_settings: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENABLE_ROUTE_BATCHING", "true")


async def route(team: Fleet) -> dict[str, Any]:
    rider = team.riders[0]
    reply = await team.client.get(f"/api/riders/{rider}/route", headers=team.auth(rider))
    assert reply.status_code == 200 and "no-store" in reply.headers["cache-control"]
    result: dict[str, Any] = reply.json()
    return result


async def assigned(team: Fleet, metres: float) -> UUID:
    order = await team.create_order(lat=18.52 + metres / 111195, lng=73.86)
    await team.pay_and_prepare(order)
    await assign(team, order)
    return order


@pytest.mark.parametrize(
    ("a", "b", "gap", "expected"),
    [
        (2000, 2400, 400, 1),
        (2400, 2000, 400, 2),
        (2000, 2400, 4400, None),
        (1000, 1000, 0, 1),
        (0, 0, 0, None),
        # Exactly ten percent saved, then just below.
        (500, 500, 400, 1),
        (500, 500, 400.01, None),
        # Exactly three added minutes, then just above.
        (1000, 1000, 2000 / 3.75, 1),
        (1000, 1000, 2000 / 3.75 + 0.001, None),
    ],
)
async def test_unrounded_bounds_and_ties(
    fleet: Fleet,
    a: float,
    b: float,
    gap: float,
    expected: int | None,
) -> None:
    async with fleet.db.connect() as conn:
        winner = await conn.scalar(
            text(f"""
            WITH distances AS (
                SELECT 1 AS a, 2 AS b, CAST(:a AS float8) AS da,
                       CAST(:b AS float8) AS db, CAST(:gap AS float8) AS gap
            ) SELECT first_id FROM ({CHOOSE}) choice
        """),
            {"a": a, "b": b, "gap": gap},
        )
    assert winner == expected


@pytest.mark.parametrize("fleet", [(2, 2)], indirect=True)
async def test_two_private_streams_and_route_only_refresh(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    rider, outsider = fleet.riders
    url = f"/api/riders/{rider}/route"
    assert (await fleet.client.get(url)).status_code == 401
    for who in (outsider, fleet.customer, fleet.restaurant):
        assert (await fleet.client.get(url, headers=fleet.auth(who))).status_code == 403
    other = (
        await fleet.client.post(
            "/api/eval/actors",
            json={
                "customers": 1,
                "restaurants": 0,
                "riders": 0,
                "rider_capacity": 1,
                "near": {"lat": 18.52, "lng": 73.86},
            },
        )
    ).json()["customers"][0]
    second = replace(fleet, customer=UUID(other["id"]))
    fleet.tokens[second.customer] = other["token"]
    far = await assigned(second, 2400)
    target = "SELECT initial_eta_at FROM orders WHERE id=:id"
    original = await fleet.value(target, id=far)
    hub = TrackingHub(fleet.db, Settings(enable_eval=True))
    monkeypatch.setattr(tracking, "RECHECK_SECONDS", 0.08)
    async with hub.running(), hub.subscribe(far) as wake, asyncio.timeout(10):
        row = await hub.read(far, second.customer, None)
        assert row is not None
        stream = tracking.changes(hub, wake, second.customer, row, None, int(time.time()) + 30)
        before = latest(await anext(stream))
        near = await assigned(fleet, 2000)
        plan = await route(fleet)
        assert plan["pickup"] == {"lat": 18.52, "lng": 73.86}
        assert [s["order_id"] for s in plan["stops"]] == [str(near), str(far)]
        assert plan["outbound_metres"] == pytest.approx(2400, abs=0.1)
        assert plan["saved_metres"] == pytest.approx(2000, abs=0.1)
        assert plan["stops"][1]["added_minutes"] == pytest.approx(1)
        update = await anext(stream)
        assert "event: update" in update and "id: " not in update
        assert latest(update)["eta_minutes"] == before["eta_minutes"] + 1
        assert latest(update)["version"] == before["version"]
        assert await hub.read(far, fleet.customer, None) is None
        assert all(set(stop) == {"order_id", "added_minutes"} for stop in plan["stops"])
        for team, order, companion in [(fleet, near, far), (second, far, near)]:
            other_lat = await fleet.value(
                "SELECT ST_Y(dropoff::geometry) FROM orders WHERE id=:o", o=companion
            )
            current = await hub.read(order, team.customer, None)
            assert current
            frame = tracking.frames(current, None, initial=True)
            reply = await ask(team, order)
            assert reply["eta_minutes"] == latest(frame)["eta_minutes"]
            for secret in (str(companion), str(other_lat), "stops", "pickup"):
                assert secret not in frame and secret not in str(reply)
        assert (await fleet.move(near, fleet.restaurant, "CANCELLED", reason="Closed")).is_success
        reset = await anext(stream)
        assert latest(reset) == before and "id: " not in reset
        assert (await route(fleet))["stops"] == []
        assert await fleet.value(target, id=far) == original
        await stream.aclose()


@pytest.mark.parametrize("fleet", [(1, 2)], indirect=True)
@pytest.mark.parametrize("reverse", [False, True])
async def test_either_delivery_releases_one_slot_even_out_of_order(
    fleet: Fleet, reverse: bool
) -> None:
    rider = fleet.riders[0]
    near = await assigned(fleet, 2000)
    far = await assigned(fleet, 2400)
    first, last = (far, near) if reverse else (near, far)
    assert (await fleet.move(first, rider, "PICKED_UP")).is_success
    assert (await route(fleet))["pickup"]
    assert (await fleet.move(last, rider, "PICKED_UP")).is_success
    assert (await route(fleet))["pickup"] is None
    before = await ask(fleet, last)
    async with asyncio.TaskGroup() as tasks:
        reads = [tasks.create_task(route(fleet)) for _ in range(6)]
        finished = tasks.create_task(fleet.move(first, rider, "DELIVERED"))
    assert finished.result().is_success
    for read in reads:
        assert [s["order_id"] for s in read.result()["stops"]] in ([], [str(near), str(far)])
    assert not (await route(fleet))["stops"]
    assert (await ask(fleet, last))["eta_minutes"] == before["eta_minutes"] - int(not reverse)
    slots = "SELECT count(*) FROM offers WHERE rider_id=:r AND released_at IS NULL"
    assert await fleet.value(slots, r=rider) == 1
    assert (await fleet.move(last, rider, "DELIVERED")).is_success
    assert await fleet.value(slots, r=rider) == 0


@pytest.mark.parametrize("fleet", [(1, 2)], indirect=True)
@pytest.mark.parametrize("case", ["late", "opposite", "expired", "restaurant", "pickup"])
async def test_incompatible_or_unassigned(fleet: Fleet, case: str) -> None:
    first = await assigned(fleet, 2000)
    rider = fleet.riders[0]
    if case == "late":
        assert (await fleet.move(first, rider, "PICKED_UP")).is_success
    if case == "pickup":
        await fleet.execute(
            "UPDATE actors SET origin=ST_SetSRID(ST_MakePoint(73.86,18.521),4326) WHERE id=:r",
            r=fleet.restaurant,
        )
    if case == "restaurant":
        actor = (
            await fleet.client.post(
                "/api/eval/actors",
                json={
                    "customers": 0,
                    "restaurants": 1,
                    "riders": 0,
                    "rider_capacity": 1,
                    "near": {"lat": 18.52, "lng": 73.86},
                },
            )
        ).json()["restaurants"][0]
        fleet.tokens[UUID(actor["id"])] = actor["token"]
        fleet = replace(fleet, restaurant=UUID(actor["id"]))
    if case == "expired":
        second = await fleet.ready()
        await match(fleet)
        assert not (await route(fleet))["stops"]
        await fleet.execute("UPDATE offers SET expires_at=now() WHERE order_id=:id", id=second)
        await dispatch.sweep(fleet.db, enable_eval=True)
    else:
        await assigned(fleet, -2400 if case == "opposite" else 2400)
    assert not (await route(fleet))["stops"]


@pytest.mark.parametrize("fleet", [(1, 1), (1, 3)], indirect=True)
async def test_only_exactly_two_active_assignments(fleet: Fleet) -> None:
    rider = fleet.riders[0]
    count = await fleet.value("SELECT rider_capacity FROM actors WHERE id=:r", r=rider)
    for i in range(3 if count == 3 else 1):
        await assigned(fleet, 2000 + 100 * i)
    assert not (await route(fleet))["stops"]


@pytest.mark.parametrize("fleet", [(1, 2)], indirect=True)
async def test_stale_jitter_and_rollback(fleet: Fleet, monkeypatch: pytest.MonkeyPatch) -> None:
    rider = fleet.riders[0]
    near = await assigned(fleet, 2000)
    far = await assigned(fleet, 2400)
    original = await route(fleet)
    assert (await fleet.ping(rider, lat=18.5201)).is_success
    assert await route(fleet) == original
    paired = await ask(fleet, far)
    monkeypatch.setenv("ENABLE_ROUTE_BATCHING", "false")
    app = create_app()
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        assert (
            await client.get(f"/api/riders/{rider}/route", headers=fleet.auth(rider))
        ).status_code == 404
        assert (
            "/api/riders/{rider_id}/route"
            not in (await client.get("/openapi.json")).json()["paths"]
        )
        assert (await ask(replace(fleet, client=client), far))["eta_minutes"] == paired[
            "eta_minutes"
        ] - 1
    await fleet.execute(
        "UPDATE rider_locations SET received_at=now()-interval '61 seconds' WHERE rider_id=:r",
        r=rider,
    )
    for order in (near, far):
        reply = await ask(fleet, order)
        assert reply["gps_stale"] and reply["eta_minutes"] is None
    assert await route(fleet) == original


@pytest.mark.parametrize("fleet", [(1, 2)], indirect=True)
async def test_first_drop_refreshes_second_stream_without_a_milestone(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    rider = fleet.riders[0]
    near = await assigned(fleet, 2000)
    far = await assigned(fleet, 2400)
    for order in (near, far):
        assert (await fleet.move(order, rider, "PICKED_UP")).is_success
    hub = TrackingHub(fleet.db, Settings(enable_eval=True))
    monkeypatch.setattr(tracking, "RECHECK_SECONDS", 0.08)
    async with hub.running(), hub.subscribe(far) as signal, asyncio.timeout(6):
        initial = await hub.read(far, fleet.customer, None)
        assert initial
        stream = tracking.changes(hub, signal, fleet.customer, initial, None, int(time.time()) + 30)
        before = latest(await anext(stream))
        assert (await fleet.move(near, rider, "DELIVERED")).is_success
        chunk = await anext(stream)
        assert "id: " not in chunk and "milestone" not in chunk
        assert latest(chunk) == before | {"eta_minutes": before["eta_minutes"] - 1}
        await stream.aclose()


@pytest.mark.parametrize("fleet", [(1, 2)], indirect=True)
async def test_pin_and_route_recheck_live_account_with_active_assignments(fleet: Fleet) -> None:
    rider = fleet.riders[0]
    first = await assigned(fleet, 2000)
    second = await assigned(fleet, 2400)
    assert (await fleet.move(first, rider, "PICKED_UP")).is_success
    base = f"/api/riders/{rider}"
    headers = fleet.auth(rider)
    path = f"{base}/assignments/{first}/pin"
    assert (await fleet.client.get(path, headers=headers)).is_success
    other = await fleet.client.get(f"{base}/assignments/{second}/pin", headers=headers)
    assert other.status_code == 403
    assert len((await route(fleet))["stops"]) == 2
    await fleet.execute("UPDATE actors SET enabled=false WHERE id=:r", r=rider)
    for url in (path, f"{base}/route"):
        result = await fleet.client.get(url, headers=headers)
        assert result.status_code == 401
        assert "lat" not in result.json() and "stops" not in result.json()
