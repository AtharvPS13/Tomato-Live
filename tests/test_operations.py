"""Exercise live diagnostics against the actual queue and reservation tables."""

import os
from collections.abc import AsyncIterator
from uuid import uuid4

import pytest
from pydantic import SecretStr

from tests.fleet import Fleet
from tests.test_dispatch import accept, inbox, match
from tomato.auth import Actor, Role, issue_token

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.integration,
    pytest.mark.skipif(os.environ.get("RUN_INTEGRATION") != "1", reason="requires PostGIS"),
    pytest.mark.parametrize("client", [True], indirect=True),
]
PATH = "/api/admin/dispatch-health"


@pytest.fixture
async def admin(fleet: Fleet) -> AsyncIterator[Actor]:
    actor = Actor(id=uuid4(), role=Role.ADMIN)
    await fleet.execute(
        "INSERT INTO actors(id,role,username,password_hash) VALUES (:id,'admin',:name,'unused')",
        id=actor.id,
        name=actor.id.hex,
    )
    try:
        yield actor
    finally:
        await fleet.execute("DELETE FROM actors WHERE id=:id", id=actor.id)


def auth(admin: Actor) -> dict[str, str]:
    token = issue_token(admin, SecretStr(os.environ["JWT_SECRET"]))
    return {"Authorization": f"Bearer {token}"}


async def test_access_scope_and_revocation(fleet: Fleet, admin: Actor) -> None:
    assert (await fleet.client.get(PATH)).status_code == 401
    for actor in (fleet.customer, fleet.restaurant, *fleet.riders):
        assert (await fleet.client.get(PATH, headers=fleet.auth(actor))).status_code == 403
    assert (await fleet.client.get(PATH + "?scope=demo", headers=auth(admin))).status_code == 404
    assert (await fleet.client.get(PATH + "?scope=all", headers=auth(admin))).status_code == 422

    regular = await fleet.client.get(PATH, headers=auth(admin))
    assert regular.status_code == 200
    assert regular.json()["scope"] == "regular"
    assert regular.json()["enabled_riders"] == 0
    evaluation = await fleet.client.get(PATH + "?scope=evaluation", headers=auth(admin))
    assert evaluation.status_code == 200
    assert evaluation.headers["cache-control"] == "private, no-store"
    assert evaluation.json()["enabled_riders"] == 2
    for actor in (fleet.customer, fleet.restaurant, *fleet.riders):
        assert str(actor) not in evaluation.text

    await fleet.execute("UPDATE actors SET enabled=false WHERE id=:id", id=admin.id)
    assert (await fleet.client.get(PATH, headers=auth(admin))).status_code == 401


async def test_capacity_and_queue_snapshot(fleet: Fleet, admin: Actor) -> None:
    path = PATH + "?scope=evaluation"
    first, second = fleet.riders
    order = await fleet.ready()
    await fleet.execute(
        "UPDATE rider_locations SET received_at=now()-interval '61 seconds' WHERE rider_id=:rider",
        rider=second,
    )
    assert await fleet.value("SELECT count(*) FROM dispatch_jobs WHERE order_id=:o", o=order) == 1

    result = await fleet.client.get(path, headers=auth(admin))
    assert result.status_code == 200
    start = result.json()
    assert start["enabled_riders"] == 2
    assert start["online_riders"] == 1
    assert start["offline_riders"] == 1
    assert start["total_slots"] == 2
    assert start["online_slots"] == start["available_online_slots"] == 1
    assert start["occupied_slots"] == 0
    assert start["queued_jobs"] == start["due_jobs"] == 1
    assert start["oldest_queued_ready_seconds"] >= 0

    await match(fleet)
    offer = (await inbox(fleet, first))[0]
    pending = (await fleet.client.get(path, headers=auth(admin))).json()
    assert pending["pending_offers"] == pending["occupied_slots"] == 1
    assert pending["available_online_slots"] == 0
    assert pending["queued_jobs"] == 0
    assert (await accept(fleet, first, offer["offer_id"])).status_code == 200
    waiting = await fleet.ready()
    failed = await fleet.ready()
    await fleet.execute(
        """
        UPDATE dispatch_jobs SET wait_reason='NO_SUPPLY', run_at=now()+interval '1 hour'
        WHERE order_id=:id
        """,
        id=waiting,
    )
    await fleet.execute(
        "UPDATE dispatch_jobs SET failed_at=now(), wait_reason='ERROR' WHERE order_id=:id",
        id=failed,
    )
    final = await fleet.client.get(path, headers=auth(admin))
    assert final.status_code == 200
    snapshot = final.json()
    assert snapshot["assigned_offers"] == snapshot["occupied_slots"] == 1
    assert snapshot["pending_offers"] == 0
    assert snapshot["queued_jobs"] == snapshot["supply_waiting_jobs"] == 1
    assert snapshot["quarantined_jobs"] == 1
    assert snapshot["due_jobs"] == 0
    assert snapshot["available_online_slots"] == 0
    assert await fleet.value("SELECT status FROM orders WHERE id=:id", id=waiting) == "READY"
    assert (
        await fleet.value("SELECT count(*) FROM dispatch_jobs WHERE order_id=:id", id=failed) == 1
    )

    assert (await fleet.move(order, first, "PICKED_UP")).status_code == 200
    assert (await fleet.move(order, first, "DELIVERED")).status_code == 200
    recovered = (await fleet.client.get(path, headers=auth(admin))).json()
    assert recovered["occupied_slots"] == recovered["assigned_offers"] == 0
    assert recovered["available_online_slots"] == 1
