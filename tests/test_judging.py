"""The evaluator and the interactive demo share a deployment, not credentials."""

import os
import secrets
from collections.abc import AsyncIterator
from uuid import uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import text

from tests.fleet import Fleet
from tests.reservations import audit_reservations
from tests.test_dispatch import accept, inbox
from tests.test_payments import message, signature
from tests.test_pickup_eta import approach
from tests.test_storefront import cart, login
from tomato import dispatch
from tomato.config import Settings
from tomato.db import create_engine

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.integration,
    pytest.mark.skipif(os.environ.get("RUN_INTEGRATION") != "1", reason="requires PostGIS"),
    pytest.mark.parametrize("client", [True], indirect=True),
]


@pytest.fixture(autouse=True)
async def judging(monkeypatch: pytest.MonkeyPatch, auth_settings: None) -> AsyncIterator[None]:
    for name in (
        "JUDGING",
        "DEMO_STORE",
        "HANDOFF_CODE",
        "FLEET_TRAFFIC",
        "ROUTE_BATCHING",
        "RATE_LIMITS",
    ):
        monkeypatch.setenv("ENABLE_" + name, "true")
    monkeypatch.setenv("EVAL_WEBHOOK_SECRET", secrets.token_hex(32))
    db = create_engine(Settings())
    try:
        async with db.connect() as conn:
            assert not await conn.scalar(text("SELECT EXISTS(SELECT FROM actors WHERE is_demo)"))
        try:
            yield
        finally:
            async with db.begin() as conn:
                await conn.execute(
                    text(
                        "DELETE FROM orders WHERE customer_id IN "
                        "(SELECT id FROM actors WHERE is_demo)"
                    )
                )
                await conn.execute(text("DELETE FROM actors WHERE is_demo"))
    finally:
        await db.dispose()


async def test_judging_delivery_with_all_demo_features(fleet: Fleet) -> None:
    client = fleet.client
    assert "/api/eval/actors" in (await client.get("/openapi.json")).json()["paths"]
    await approach(fleet)
    near, far = fleet.riders
    fleet.signing_env = "EVAL_WEBHOOK_SECRET"
    order = await fleet.ready()
    assert await dispatch.match_once(
        fleet.db,
        enable_eval=True,
        enable_judging=True,
        enable_pickup_eta=True,
        enable_fleet_traffic=True,
    )
    # The closer rider is moving slowly enough that the demo would prefer the other.
    assert not await inbox(fleet, far)
    (offer,) = await inbox(fleet, near)
    assert (await accept(fleet, near, offer["offer_id"])).status_code == 200
    assert (await fleet.move(order, near, "PICKED_UP")).status_code == 200
    for question in ("Where is my order?", "Why is it late?"):
        answer = await client.post(
            "/api/support/ask",
            headers=fleet.auth(fleet.customer),
            json={"order_id": str(order), "question": question},
        )
        assert answer.status_code == 200 and answer.json()["status"] == "PICKED_UP"
    pin = await client.get(f"/api/orders/{order}/handoff", headers=fleet.auth(fleet.customer))
    assert pin.status_code == 404
    assert (await fleet.move(order, far, "DELIVERED")).status_code == 403
    assert (await fleet.move(order, near, "DELIVERED")).status_code == 200
    await audit_reservations(fleet, completed=1)


async def test_payment_signers_and_replays_are_scoped(fleet: Fleet) -> None:
    client = fleet.client
    demo = await login(client, "customer")
    checkout = await client.post(
        "/api/orders",
        json=await cart(client, demo),
        headers=demo | {"Idempotency-Key": uuid4().hex},
    )
    assert checkout.status_code == 201
    demo_id = checkout.json()["id"]
    event_id = "demo:" + demo_id
    order = await fleet.create_order()
    body = message(str(order), event_id)
    demo_body = message(demo_id, event_id, checkout.json()["total"])

    async def pay(raw: bytes, key: str) -> int:
        result = await client.post(
            "/api/payments/webhook",
            content=raw,
            headers={"X-Signature": signature(raw, os.environ[key])},
        )
        return result.status_code

    assert await pay(body, "WEBHOOK_SECRET") == 404
    assert await pay(demo_body, "EVAL_WEBHOOK_SECRET") == 404
    assert await pay(body, "EVAL_WEBHOOK_SECRET") == 200
    assert await pay(body, "EVAL_WEBHOOK_SECRET") == 409
    assert (
        await client.post(f"/api/orders/{demo_id}/demo-payment", headers=demo)
    ).status_code == 200


async def test_regular_restaurant_cannot_receive_evaluation_orders(fleet: Fleet) -> None:
    shop = uuid4()
    await fleet.execute(
        """
        INSERT INTO actors (id, username, password_hash, role, origin)
        VALUES (:id, :name, 'unused', 'restaurant', ST_SetSRID(ST_MakePoint(73,18),4326))
    """,
        id=shop,
        name=shop.hex,
    )
    try:
        response = await fleet.client.post(
            "/api/orders",
            headers=fleet.auth(fleet.customer) | {"Idempotency-Key": uuid4().hex},
            json={
                "restaurant_id": str(shop),
                "total": 12900,
                "delivery": {"lat": 18.53, "lng": 73.87},
            },
        )
        assert response.status_code == 404
    finally:
        await fleet.execute("DELETE FROM actors WHERE id=:id", id=shop)


async def test_shared_ingress_keeps_demo_roles_independent(client: AsyncClient) -> None:
    for _ in range(10):
        await login(client, "customer")
    limited = await client.post(
        "/api/auth/login", json={"username": "customer", "password": "1234"}
    )
    assert limited.status_code == 429 and int(limited.headers["Retry-After"]) > 0
    await login(client, "rider")
