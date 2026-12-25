"""Traffic evidence must affect both matching and customer ETA, without leaking peers."""

import os
from uuid import UUID

import pytest
from sqlalchemy import text

from tests.fleet import Fleet
from tests.test_pickup_eta import fix
from tests.test_support import ask
from tests.test_tracking import assign
from tomato import dispatch, tracking
from tomato.config import Settings
from tomato.tracking_hub import TrackingHub

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.integration,
    pytest.mark.skipif(os.environ.get("RUN_INTEGRATION") != "1", reason="requires PostGIS"),
    pytest.mark.parametrize("client", [True], indirect=True),
    pytest.mark.parametrize("fleet", [(6, 1)], indirect=True),
]


@pytest.fixture(autouse=True)
def traffic_enabled(
    monkeypatch: pytest.MonkeyPatch, auth_settings: None, request: pytest.FixtureRequest
) -> None:
    monkeypatch.setenv("ENABLE_FLEET_TRAFFIC", "true")
    if "paired_mode" in request.fixturenames:
        monkeypatch.setenv("ENABLE_ROUTE_BATCHING", str(request.getfixturevalue("paired_mode")))


async def positions(fleet: Fleet) -> None:
    # A cold-start rider 1.11 km north, another 1.50 km south.
    await fix(fleet, fleet.riders[0], 18.53, 120)
    await fix(fleet, fleet.riders[1], 18.5065, 120)
    for rider in fleet.riders[2:]:
        # Two accepted slow segments per peer, in the first rider's cell.
        await fix(fleet, rider, 18.5302, 120)
        await fix(fleet, rider, 18.5301, 5)
        await fix(fleet, rider, 18.53, 5)


async def reserve(fleet: Fleet, *, traffic: bool) -> UUID:
    order = await fleet.ready()
    assert await dispatch.match_once(
        fleet.db, enable_eval=True, enable_pickup_eta=True, enable_fleet_traffic=traffic
    )
    chosen = await fleet.value("SELECT rider_id FROM offers WHERE order_id=:o", o=order)
    assert isinstance(chosen, UUID)
    return chosen


async def test_farther_rider_reaches_pickup_sooner_and_capacity_still_applies(fleet: Fleet) -> None:
    await positions(fleet)
    near, far = fleet.riders[:2]
    assert await reserve(fleet, traffic=True) == far
    assert await reserve(fleet, traffic=True) == near
    async with fleet.db.connect() as conn:
        assert (
            await conn.scalar(text("SELECT current_setting('tomato.pickup_eta',true)")) != "fleet"
        )


@pytest.mark.parametrize("case", ["disabled", "expired", "held", "insufficient", "split"])
async def test_unreliable_or_disabled_signal_keeps_individual_ranking(
    fleet: Fleet, case: str
) -> None:
    await positions(fleet)
    peer = fleet.riders[-1]
    if case == "expired":
        await fleet.execute(
            "UPDATE rider_locations SET received_at=now()-interval '31 seconds' WHERE rider_id=:r",
            r=peer,
        )
    elif case == "held":
        assert (await fleet.ping(peer, lat=19)).status_code == 202
    elif case == "insufficient":
        await fix(fleet, peer, 18.53, 5)
    elif case == "split":
        # The last peer moves beyond the cell on a new trusted track.
        await fix(fleet, peer, 18.5412, 120)
        await fix(fleet, peer, 18.5411, 5)
        await fix(fleet, peer, 18.541, 5)
    assert await reserve(fleet, traffic=case != "disabled") == fleet.riders[0]


@pytest.mark.parametrize("paired_mode", [False, True])
async def test_tracking_and_support_share_the_live_adjustment(
    fleet: Fleet, paired_mode: bool
) -> None:
    await positions(fleet)
    order = await fleet.ready()
    # Assign via the original policy to observe the slower area directly.
    await assign(fleet, order)
    rider = fleet.riders[0]
    assert Settings().enable_route_batching is paired_mode
    hub = TrackingHub(fleet.db, Settings(enable_eval=True))
    async with hub.running():
        for stage in ("READY", "PICKED_UP"):
            if stage == "PICKED_UP":
                assert (await fleet.move(order, rider, stage)).is_success
            baseline = await fleet.value(
                "SELECT eta_minutes FROM order_tracking WHERE id=:o", o=order
            )
            assert isinstance(baseline, int)
            row = await hub.read(order, fleet.customer, None)
            assert row is not None
            view = tracking.snapshot(row)
            assert view["traffic_adjusted"] is True
            assert view["eta_minutes"] == baseline + 2
            assert (await ask(fleet, order))["eta_minutes"] == view["eta_minutes"]
            assert all(str(peer) not in str(view) for peer in fleet.riders)
        await fleet.execute(
            "UPDATE rider_locations SET received_at=now()-interval '31 seconds' "
            "WHERE rider_id=ANY(:ids)",
            ids=fleet.riders[2:],
        )
        refreshed = await hub.read(order, fleet.customer, None)
        assert refreshed is not None and refreshed["eta_minutes"] == baseline
        assert "traffic_adjusted" not in tracking.snapshot(refreshed)
        await fleet.execute(
            "UPDATE rider_locations SET received_at=now()-interval '61 seconds' WHERE rider_id=:r",
            r=rider,
        )
        stale = await hub.read(order, fleet.customer, None)
        assert stale is not None and stale["eta_minutes"] is None


async def test_no_double_penalty_and_limit_to_first_six_hundred_metres(fleet: Fleet) -> None:
    async with fleet.db.connect() as conn:
        assert await conn.scalar(text("SELECT fleet_seconds(1000,10,10)")) == pytest.approx(450)
        assert await conn.scalar(text("SELECT fleet_seconds(1000,20,10)")) == pytest.approx(360)
        assert await conn.scalar(text("SELECT fleet_seconds(100,20,10)")) == pytest.approx(45)
        assert await conn.scalar(text("SELECT fleet_seconds(1000,NULL,NULL)")) == pytest.approx(225)
