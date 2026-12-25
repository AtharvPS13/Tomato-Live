"""Delivery proof does not expose customer data or change reservation rules."""

import asyncio
import os
from uuid import UUID

import pytest

from tests.fleet import Fleet
from tests.reservations import audit_reservations
from tests.test_dispatch import accept, inbox, match

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.integration,
    pytest.mark.skipif(os.environ.get("RUN_INTEGRATION") != "1", reason="requires PostGIS"),
    pytest.mark.parametrize("client", [True], indirect=True),
]


@pytest.fixture(autouse=True)
def handoff_enabled(monkeypatch: pytest.MonkeyPatch, auth_settings: None) -> None:
    monkeypatch.setenv("ENABLE_HANDOFF_CODE", "true")


async def picked(fleet: Fleet) -> tuple[UUID, UUID]:
    order = await fleet.ready()
    await match(fleet)
    for rider in fleet.riders:
        pending = await inbox(fleet, rider)
        if pending:
            assert (await accept(fleet, rider, pending[0]["offer_id"])).status_code == 200
            assert (await fleet.move(order, rider, "PICKED_UP")).status_code == 200
            return order, rider
    raise AssertionError("No assigned rider")


async def test_code_is_private_and_only_available_after_pickup(fleet: Fleet) -> None:
    order = await fleet.create_order()
    path = f"/api/orders/{order}/handoff"
    assert (await fleet.client.get(path, headers=fleet.auth(fleet.customer))).status_code == 403
    order, rider = await picked(fleet)
    path = f"/api/orders/{order}/handoff"
    for actor in [*fleet.riders, fleet.restaurant]:
        assert (await fleet.client.get(path, headers=fleet.auth(actor))).status_code == 403
    result = await fleet.client.get(path, headers=fleet.auth(fleet.customer))
    assert result.status_code == 200 and result.headers["cache-control"] == "private, no-store"
    code = result.json()["code"]
    assert len(code) == 10
    assert (await fleet.client.get(path, headers=fleet.auth(fleet.customer))).json() == {
        "code": code
    }
    detail = await fleet.client.get(f"/api/orders/{order}", headers=fleet.auth(rider))
    assert "code" not in detail.json() and code not in detail.text

    wrong = ("B" if code[0] == "A" else "A") + code[1:]
    for supplied in ({}, {"handoff_code": wrong}):
        failed = await fleet.move(order, rider, "DELIVERED", **supplied)
        assert failed.status_code == 422
        assert code not in failed.text
    assert await fleet.value("SELECT status FROM orders WHERE id=:id", id=order) == "PICKED_UP"
    await audit_reservations(fleet, completed=0, live=1)

    other = next(r for r in fleet.riders if r != rider)
    assert (await fleet.move(order, other, "DELIVERED", handoff_code=code)).status_code == 403
    replies = await asyncio.gather(
        *(fleet.move(order, rider, "DELIVERED", handoff_code=code.lower()) for _ in range(2))
    )
    assert sum(reply.status_code == 200 for reply in replies) == 1
    assert all(reply.status_code in (200, 403, 409) for reply in replies)
    assert (await fleet.client.get(path, headers=fleet.auth(fleet.customer))).status_code == 403
    await audit_reservations(fleet, completed=1)


async def test_code_is_bound_to_one_order(fleet: Fleet) -> None:
    first, first_rider = await picked(fleet)
    second, second_rider = await picked(fleet)
    code1 = (
        await fleet.client.get(f"/api/orders/{first}/handoff", headers=fleet.auth(fleet.customer))
    ).json()["code"]
    code2 = (
        await fleet.client.get(f"/api/orders/{second}/handoff", headers=fleet.auth(fleet.customer))
    ).json()["code"]
    assert code1 != code2
    assert (
        await fleet.move(second, second_rider, "DELIVERED", handoff_code=code1)
    ).status_code == 422
    assert (
        await fleet.move(first, first_rider, "DELIVERED", handoff_code=code1)
    ).status_code == 200
    assert (
        await fleet.move(second, second_rider, "DELIVERED", handoff_code=code2)
    ).status_code == 200
    await audit_reservations(fleet, completed=2)
