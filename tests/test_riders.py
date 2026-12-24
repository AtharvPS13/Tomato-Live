import asyncio
import math
import os
from uuid import UUID

import pytest
from httpx import ASGITransport, AsyncClient

from tests.fleet import Fleet
from tomato.api import create_app
from tomato.riders import Candidate, nearest_rider

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.integration,
    pytest.mark.skipif(os.environ.get("RUN_INTEGRATION") != "1", reason="requires PostGIS"),
    pytest.mark.parametrize("client", [True], indirect=True),
]


async def nearest(fleet: Fleet, order: UUID) -> Candidate | None:
    async with fleet.db.connect() as conn:
        return await nearest_rider(conn, order)


async def test_only_owner_can_ping_and_invalid_fixes_do_not_refresh(fleet: Fleet) -> None:
    rider, other = fleet.riders
    url = f"/api/riders/{rider}/location"
    payload = {"lat": 18, "lng": 74}
    assert (await fleet.client.post(url, json=payload)).status_code == 401
    for actor in (other, fleet.restaurant, fleet.customer):
        r = await fleet.client.post(url, headers=fleet.auth(actor), json=payload)
        assert r.status_code == 403
    for invalid in (
        {"lat": 90.1},
        {"lng": -181},
        {"lat": True},
        {"lng": "73.86"},
        {"sequence": -1},
        {"sequence": True},
        {"received_at": "2035-01-01"},
    ):
        assert (await fleet.ping(rider, **invalid)).status_code == 422
    assert await fleet.value("SELECT revision FROM rider_locations WHERE rider_id=:r", r=rider) == 1
    await fleet.execute("DELETE FROM rider_locations WHERE rider_id=:r", r=rider)
    first = await fleet.ping(rider, lat=-90, lng=180, sequence=0)
    assert first.status_code == 200 and first.json()["revision"] == 1
    # Allow time to travel from the pole before testing the next valid fix.
    await fleet.execute(
        "UPDATE rider_locations SET received_at=now()-interval '7 days' WHERE rider_id=:r",
        r=rider,
    )
    second = await fleet.ping(rider, lat=18.51, lng=73.85)
    assert second.status_code == 200 and second.json()["revision"] == 2
    assert (
        await fleet.value(
            """
        SELECT count(*) FROM rider_locations WHERE rider_id=:r
            AND ST_X(position::geometry)=73.85 AND ST_Y(position::geometry)=18.51
            AND received_at = CAST(:ts AS timestamptz)
    """,
            r=rider,
            ts=second.json()["received_at"],
        )
        == 1
    )


async def test_concurrent_sequence_never_moves_backwards(fleet: Fleet) -> None:
    rider = fleet.riders[0]
    calls = await asyncio.gather(
        *(fleet.ping(rider, lat=18.52 + i / 100000, sequence=i) for i in range(1, 13))
    )
    assert calls[-1].status_code == 200
    for seq in (11, 12):
        assert (await fleet.ping(rider, sequence=seq)).status_code == 409
    assert await fleet.value(
        """
        SELECT device_sequence=12 AND abs(ST_Y(position::geometry)-18.52012)<1e-8
            AND received_at=CAST(:ts AS timestamptz) FROM rider_locations WHERE rider_id=:r
    """,
        r=rider,
        ts=calls[-1].json()["received_at"],
    )


async def test_nearest_uses_pickup_freshness_and_stable_ties(fleet: Fleet) -> None:
    order = await fleet.ready()
    first, second = fleet.riders
    assert await nearest(fleet, order) == Candidate(first, 1)
    assert (await fleet.ping(first, lat=18.5205, lng=73.86)).status_code == 200
    assert await nearest(fleet, order) == Candidate(second, 1)
    await fleet.execute(
        """
        UPDATE rider_locations SET received_at=clock_timestamp()-interval '60 seconds'
        WHERE rider_id=:r
    """,
        r=second,
    )
    assert await nearest(fleet, order) == Candidate(first, 1)
    await fleet.execute("UPDATE actors SET enabled=false WHERE id=:r", r=first)
    assert await nearest(fleet, order) is None
    assert (await fleet.ping(second)).status_code == 200
    assert await nearest(fleet, order) == Candidate(second, 1)


@pytest.mark.parametrize("fleet", [(1, 1)], indirect=True)
async def test_spherical_radius_boundary(fleet: Fleet) -> None:
    order = await fleet.ready()
    rider = fleet.riders[0]
    await fleet.execute(
        "UPDATE rider_locations SET received_at=now()-interval '2 minutes' WHERE rider_id=:r",
        r=rider,
    )
    for metres in (2999.99, 3000.01):
        delta = math.degrees(metres / 6371008.771415)
        assert (await fleet.ping(rider, lat=18.52 + delta)).status_code == 200
        assert (await nearest(fleet, order) is not None) == (metres < 3000)


@pytest.mark.parametrize("fleet", [(11, 1)], indirect=True)
async def test_exclude_full_riders_before_taking_nearest(fleet: Fleet) -> None:
    order = await fleet.ready()
    last = fleet.riders[-1]
    assert (await fleet.ping(last, lat=18.5205)).status_code == 200
    for rider in fleet.riders[:-1]:
        await fleet.execute(
            """
            INSERT INTO offers(order_id,rider_id,slot_no) VALUES (:o,:r,1)
        """,
            o=await fleet.ready(),
            r=rider,
        )
    assert await nearest(fleet, order) == Candidate(last, 1)


async def test_gps_write_checks_account_in_database(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    rider = fleet.riders[0]
    monkeypatch.setenv("ENABLE_EVAL", "false")
    app = create_app()
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                f"/api/riders/{rider}/location",
                headers=fleet.auth(rider),
                json={"lat": 0, "lng": 0},
            )
            assert response.status_code == 401
    await fleet.execute("UPDATE actors SET enabled=false WHERE id=:r", r=rider)
    assert (await fleet.ping(rider)).status_code == 401
    assert await fleet.value("SELECT revision FROM rider_locations WHERE rider_id=:r", r=rider) == 1


@pytest.mark.parametrize("fleet", [(1, 1)], indirect=True)
async def test_unconfirmed_jumps_never_restore_dispatch_eligibility(fleet: Fleet) -> None:
    rider = fleet.riders[0]
    order = await fleet.ready()
    await fleet.execute(
        "UPDATE rider_locations SET received_at=now()-interval '61 seconds' WHERE rider_id=:r",
        r=rider,
    )
    assert (await fleet.ping(rider, lat=19.0)).status_code == 202
    await fleet.execute(
        "UPDATE rider_locations SET pending_at=now()-interval '16 seconds' WHERE rider_id=:r",
        r=rider,
    )
    # An expired candidate cannot be confirmed, even at identical coordinates.
    assert (await fleet.ping(rider, lat=19.0)).status_code == 202
    await fleet.execute(
        "UPDATE rider_locations SET pending_at=now()-interval '5 seconds' WHERE rider_id=:r",
        r=rider,
    )
    assert (await fleet.ping(rider, lat=19.5)).status_code == 202
    assert await fleet.value(
        """
        SELECT revision=1 AND ST_Y(position::geometry)=18.52
            AND ST_Y(pending_position::geometry)=19.5
            AND received_at < now()-interval '60 seconds'
        FROM rider_locations WHERE rider_id=:r
        """,
        r=rider,
    )
    assert await nearest(fleet, order) is None
    assert (await fleet.ping(rider, lat=18.5201)).status_code == 200
    assert await nearest(fleet, order) == Candidate(rider, 1)
    assert await fleet.value(
        "SELECT revision=2 AND pending_at IS NULL FROM rider_locations WHERE rider_id=:r", r=rider
    )
    assert (await fleet.ping(rider, lat=19.5)).status_code == 202
    assert await nearest(fleet, order) == Candidate(rider, 1)


@pytest.mark.parametrize("fleet", [(5, 1)], indirect=True)
async def test_mixed_gps_batch_preserves_each_outcome(fleet: Fleet) -> None:
    first, stale, jump, disabled, unsequenced = fleet.riders
    assert (await fleet.ping(stale, sequence=7)).status_code == 200
    await fleet.execute("UPDATE actors SET enabled=false WHERE id=:r", r=disabled)
    results = await asyncio.gather(
        fleet.ping(first, sequence=2**63 - 1),
        fleet.ping(stale, sequence=6),
        fleet.ping(jump, sequence=1, lat=19.50),
        fleet.ping(disabled, sequence=2),
        fleet.ping(unsequenced),
    )
    assert [r.status_code for r in results] == [200, 409, 202, 401, 200]
    assert results[0].json()["revision"] == results[4].json()["revision"] == 2
    assert results[2].json()["revision"] == 1
    assert (
        await fleet.value(
            """SELECT count(*) FROM rider_locations
           WHERE (rider_id=:first AND device_sequence=9223372036854775807)
              OR (rider_id=:stale AND device_sequence=7 AND revision=2)
              OR (rider_id=:jump AND pending_at IS NOT NULL AND revision=1)
              OR (rider_id=:disabled AND device_sequence IS NULL AND revision=1)
              OR (rider_id=:plain AND device_sequence IS NULL AND revision=2)""",
            first=first,
            stale=stale,
            jump=jump,
            disabled=disabled,
            plain=unsequenced,
        )
        == 5
    )


async def test_cancelled_waiter_does_not_cancel_shared_commit(fleet: Fleet) -> None:
    from tomato.commands import CommandPool
    from tomato.config import Settings
    from tomato.riders import LocationWriter, Ping

    commands = CommandPool(Settings())
    async with commands.pool:
        writer = LocationWriter(commands, True)
        first, second = fleet.riders
        data = Ping(lat=18.52, lng=73.86, sequence=10)
        left = asyncio.create_task(writer.write(first, data))
        right = asyncio.create_task(writer.write(second, data))
        await asyncio.sleep(0)
        assert len(writer.active) == 1
        left.cancel()
        with pytest.raises(asyncio.CancelledError):
            await left
        row = await right
        assert row is not None and row["id"] == second and row["revision"] == 2
        await writer.drain()
        assert not writer.active and not writer.pending
        assert (
            await fleet.value(
                "SELECT count(*) FROM rider_locations WHERE rider_id=ANY(:ids) "
                "AND device_sequence=10",
                ids=fleet.riders,
            )
            == 2
        )
