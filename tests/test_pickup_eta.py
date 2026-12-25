"""Pickup ranking from trusted fixes, using real PostGIS triggers and reservations."""

import os
from uuid import UUID

import pytest
from sqlalchemy import text

from tests.fleet import Fleet
from tomato import dispatch

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.integration,
    pytest.mark.skipif(os.environ.get("RUN_INTEGRATION") != "1", reason="requires PostGIS"),
    pytest.mark.parametrize("client", [True], indirect=True),
]


async def fix(fleet: Fleet, rider: UUID, lat: float, seconds: int) -> None:
    # Advance server time between real pings without waiting for wall-clock samples.
    await fleet.execute(
        "UPDATE rider_locations SET received_at=now()-:s*interval '1 second' WHERE rider_id=:r",
        s=seconds,
        r=rider,
    )
    assert (await fleet.ping(rider, lat=lat)).status_code == 200


async def approach(fleet: Fleet, *, far_lat: float = 18.526) -> None:
    near, far = fleet.riders
    # Start with a cold fix. Two 11 m steps over five seconds each give ~8 km/h.
    await fix(fleet, near, 18.5242, 120)
    await fix(fleet, near, 18.5241, 5)
    await fix(fleet, near, 18.524, 5)
    await fix(fleet, far, far_lat, 120)


async def offer(fleet: Fleet, *, enabled: bool = True) -> UUID:
    order = await fleet.ready()
    assert await dispatch.match_once(fleet.db, enable_eval=True, enable_pickup_eta=enabled)
    chosen = await fleet.value("SELECT rider_id FROM offers WHERE order_id=:o", o=order)
    assert isinstance(chosen, UUID)
    return chosen


@pytest.mark.parametrize("enabled", [False, True])
async def test_slow_nearer_rider_and_free_slots(fleet: Fleet, enabled: bool) -> None:
    await approach(fleet)
    near, far = fleet.riders
    # 445 m at the 10 km/h floor vs 667 m at the 20 km/h reference speed.
    assert await offer(fleet, enabled=enabled) == (far if enabled else near)
    assert await offer(fleet, enabled=enabled) == (near if enabled else far)


@pytest.mark.parametrize("age,expected", [(31, 0), (61, 1)])
async def test_slowdown_expires_before_location(fleet: Fleet, age: int, expected: int) -> None:
    await approach(fleet)
    await fleet.execute(
        "UPDATE rider_locations SET received_at=now()-:s*interval '1 second' WHERE rider_id=:r",
        s=age,
        r=fleet.riders[0],
    )
    assert await offer(fleet) == fleet.riders[expected]


async def test_ignore_small_savings_and_do_not_leak_mode(fleet: Fleet) -> None:
    near, _ = fleet.riders
    await approach(fleet, far_lat=18.5278)
    # At 10 km/h the model predicts a five-second difference, inside the 15s margin.
    assert await offer(fleet) == near
    async with fleet.db.connect() as conn:
        assert await conn.scalar(text("SELECT current_setting('tomato.pickup_eta',true)")) != "on"


async def test_only_two_consecutive_trusted_slow_samples_count(fleet: Fleet) -> None:
    near, _ = fleet.riders
    speed = "SELECT pickup_kmh FROM rider_locations WHERE rider_id=:r"
    await fix(fleet, near, 18.5242, 120)
    await fix(fleet, near, 18.5241, 5)
    assert await fleet.value(speed, r=near) is None
    await fix(fleet, near, 18.524, 5)
    assert await fleet.value(speed, r=near) == 10
    assert (await fleet.ping(near, lat=19)).status_code == 202
    assert await fleet.value(speed, r=near) == 10
    await fix(fleet, near, 18.524, 5)  # stationary
    assert await fleet.value(speed, r=near) is None
    await fix(fleet, near, 18.5239, 5)
    assert await fleet.value(speed, r=near) is None
    await fix(fleet, near, 18.5238, 5)
    assert await fleet.value(speed, r=near) == 10
    await fix(fleet, near, 18.5234, 5)  # recovered
    assert await fleet.value(speed, r=near) is None


async def test_confirmed_jump_clears_slowdown(fleet: Fleet) -> None:
    await approach(fleet)
    near, _ = fleet.riders
    assert (await fleet.ping(near, lat=18.515)).status_code == 202
    await fleet.execute(
        "UPDATE rider_locations SET pending_at=now()-interval '3 seconds' WHERE rider_id=:r",
        r=near,
    )
    assert (await fleet.ping(near, lat=18.515)).status_code == 200
    assert await fleet.value(
        "SELECT slow_kmh IS NULL AND pickup_kmh IS NULL FROM rider_locations WHERE rider_id=:r",
        r=near,
    )
    assert await offer(fleet) == near


async def test_fast_readings_never_beat_a_closer_cold_start(fleet: Fleet) -> None:
    near, far = fleet.riders
    await fix(fleet, near, 18.524, 120)
    await fix(fleet, far, 18.526, 120)
    await fix(fleet, far, 18.5255, 5)
    await fix(fleet, far, 18.525, 5)
    assert await offer(fleet) == near


async def test_radius_applies_even_if_inside_rider_is_slow(fleet: Fleet) -> None:
    near, far = fleet.riders
    await fix(fleet, near, 18.5402, 120)
    await fix(fleet, near, 18.5401, 5)
    await fix(fleet, near, 18.54, 5)
    await fix(fleet, far, 18.55, 120)
    assert await offer(fleet) == near
