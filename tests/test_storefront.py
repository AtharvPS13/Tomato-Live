import asyncio
import os
import secrets
from collections.abc import AsyncIterator
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import create_engine, text

from tomato.accounts import Credentials, provision
from tomato.api import create_app
from tomato.auth import Role
from tomato.config import Settings
from tomato.evaluation import Point

pytestmark = [
    pytest.mark.integration,
    pytest.mark.anyio,
    pytest.mark.skipif(os.environ.get("RUN_INTEGRATION") != "1", reason="requires PostGIS"),
]


async def login(client: AsyncClient, name: str, password: str = "1234") -> dict[str, str]:
    result = await client.post("/api/auth/login", json={"username": name, "password": password})
    assert result.status_code == 200, result.text
    return {"Authorization": "Bearer " + result.json()["access_token"]}


@pytest.fixture
async def store(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[AsyncClient]:
    monkeypatch.setenv("ENABLE_DEMO_STORE", "true")
    engine = create_engine(Settings().database_url, hide_parameters=True)
    with engine.begin() as conn:
        assert not conn.scalar(text("SELECT EXISTS(SELECT FROM actors WHERE is_demo)")), (
            "Use a clean disposable test database"
        )
    app = create_app()
    try:
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as http:
                yield http
    finally:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "DELETE FROM orders WHERE customer_id IN (SELECT id FROM actors WHERE is_demo)"
                )
            )
            conn.execute(text("DELETE FROM actors WHERE is_demo"))
        engine.dispose()


async def cart(client: AsyncClient, auth: dict[str, str]) -> dict[str, object]:
    menus = (await client.get("/api/restaurants", headers=auth)).json()
    assert len(menus) == len({r["id"] for r in menus}) == 6
    assert all(len(r["dishes"]) == 4 and "username" not in r for r in menus)
    return {
        "restaurant_id": menus[0]["id"],
        "delivery": {"lat": 18.538, "lng": 73.86},
        "menu_key": menus[0]["key"],
        "items": [{"dish_id": "paneer", "quantity": 2}, {"dish_id": "naan", "quantity": 1}],
        "quoted_total": 30700,
    }


async def test_demo_checkout_and_owned_kitchen(store: AsyncClient) -> None:
    assert (await store.get("/api/auth/demo")).json()["restaurant"] == "Tawa House"
    user, kitchen, other, rider = [
        await login(store, name) for name in ["customer", "restaurant", "restaurant2", "rider"]
    ]
    assert (await store.get("/api/restaurants", headers=kitchen)).status_code == 403
    assert (await store.get("/api/orders", headers=rider)).status_code == 403
    assert (await store.get("/api/orders")).status_code == 401
    data = await cart(store, user)
    headers = user | {"Idempotency-Key": "checkout"}
    for bad in [True, "1", 0, -1, 21, 1.5]:
        item = {"dish_id": "paneer", "quantity": bad}
        response = await store.post("/api/orders", json=data | {"items": [item]}, headers=headers)
        assert response.status_code == 422
    line = {"dish_id": "paneer", "quantity": 1}
    invalid: list[tuple[dict[str, object], int]] = [
        ({"items": []}, 422),
        ({"items": [line, line]}, 422),
        ({"items": [line | {"dish_id": "dosa"}]}, 422),
        ({"items": [line | {"price": 1}]}, 422),
        ({"total": 1}, 422),
        ({"quoted_total": 1}, 409),
        ({"restaurant_id": (await store.get("/api/auth/me", headers=other)).json()["id"]}, 404),
    ]
    for changed, expected in invalid:
        result = await store.post("/api/orders", json=data | changed, headers=headers)
        assert result.status_code == expected, result.text
    bare = {k: data[k] for k in ["restaurant_id", "delivery"]} | {"total": 1}
    assert (await store.post("/api/orders", json=bare, headers=headers)).status_code == 404
    results = await asyncio.gather(
        *(store.post("/api/orders", json=data, headers=headers) for _ in range(3))
    )
    assert all(r.status_code == 201 and r.json() == results[0].json() for r in results)
    order = results[0].json()["id"]
    path = "/api/orders/" + order
    queue = (await store.get("/api/orders", headers=kitchen)).json()
    assert queue["restaurant"] == "Tawa House"
    (ticket,) = queue["orders"]
    assert ticket == (await store.get(path, headers=user)).json()
    assert ticket["demo"] and ticket["total"] == 30700 and ticket["payment_status"] == "PENDING"
    assert ticket["basket"]["items"][0] == {
        "id": "paneer",
        "name": "Paneer tikka roll",
        "price": 12900,
        "quantity": 2,
    }
    assert not {"delivery", "customer_id", "pickup", "password_hash"}.intersection(ticket)
    assert not (await store.get("/api/orders", headers=other)).json()["orders"]
    assert (await store.get(path, headers=other)).status_code == 403
    accept = {"status": "ACCEPTED"}
    assert (await store.post(path + "/status", headers=kitchen, json=accept)).status_code == 409
    pay = path + "/demo-payment"
    assert (await store.post(pay, headers=kitchen)).status_code == 403
    payments = await asyncio.gather(*(store.post(pay, headers=user) for _ in range(4)))
    assert sorted(r.status_code for r in payments) == [200, 409, 409, 409]
    paid = (await store.get(path, headers=kitchen)).json()
    assert paid["payment_status"] == "PAID" and paid["version"] == 2
    assert (await store.post(path + "/status", headers=kitchen, json=accept)).status_code == 200
    assert (await store.post(pay, headers=user)).status_code == 409
    again = await store.post("/api/orders", json=data, headers=headers)
    assert again.json() == results[0].json()


async def test_cancel_payment_and_paginated_history(store: AsyncClient) -> None:
    user = await login(store, "customer")
    kitchen = await login(store, "restaurant")
    data = await cart(store, user)
    ids = []
    for i in range(21):
        result = await store.post(
            "/api/orders", json=data, headers=user | {"Idempotency-Key": str(i)}
        )
        ids.append(result.json()["id"])
    path = "/api/orders/" + ids[-1]
    cancelled = await store.post(
        path + "/status", headers=user, json={"status": "CANCELLED", "reason": "Changed my mind"}
    )
    assert cancelled.status_code == 200
    assert (await store.post(path + "/demo-payment", headers=user)).status_code == 409
    assert (await store.get(path, headers=user)).json()["payment_status"] == "PENDING"
    for auth in [user, kitchen]:
        first = (await store.get("/api/orders", headers=auth)).json()
        assert [t["id"] for t in first["orders"]] == ids[:0:-1]
        assert first["next_before"] == ids[1]
        last = (await store.get("/api/orders?before=" + ids[1], headers=auth)).json()
        assert [t["id"] for t in last["orders"]] == ids[:1] and last["next_before"] is None
        active = (await store.get("/api/orders?active=true", headers=auth)).json()
        assert [t["id"] for t in active["orders"]] == ids[-2::-1]


async def test_demo_disabled_blocks_existing_sessions(
    store: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    auth = await login(store, "customer")
    monkeypatch.setenv("ENABLE_DEMO_STORE", "false")
    app = create_app()
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as off:
            assert (await off.get("/api/auth/demo")).json() == {}
            assert (await off.get("/api/auth/me", headers=auth)).status_code == 401
            for name in ["customer", "demo:customer", "restaurant", "rider"]:
                response = await off.post(
                    "/api/auth/login", json={"username": name, "password": "1234"}
                )
                assert response.status_code in (401, 422)


@pytest.mark.parametrize("pickup_eta", [False, True])
async def test_regular_orders_cannot_be_simulated_or_dispatched_to_demo_riders(
    store: AsyncClient,
    pickup_eta: bool,
) -> None:
    engine = create_engine(Settings().database_url, hide_parameters=True)
    customer, shop = uuid4().hex, uuid4().hex
    pw = SecretStr(secrets.token_urlsafe(20))
    with engine.begin() as conn:
        buyer = provision(conn, Role.CUSTOMER, Credentials(username=customer, password=pw))
        cafe = provision(
            conn,
            Role.RESTAURANT,
            Credentials(username=shop, password=pw),
            pickup=Point(lat=18.52, lng=73.86),
            menu_key="tawa",
        )
    try:
        normal = await login(store, customer, pw.get_secret_value())
        demo = await login(store, "customer")
        rider = await login(store, "rider")
        rider_id = (await store.get("/api/auth/me", headers=rider)).json()["id"]
        ping = await store.post(
            f"/api/riders/{rider_id}/location", headers=rider, json={"lat": 18.52, "lng": 73.86}
        )
        assert ping.status_code == 200
        demo_data = await cart(store, demo)
        regular_data = demo_data | {"restaurant_id": str(cafe.id)}
        for auth, data in [(demo, regular_data), (normal, demo_data)]:
            res = await store.post(
                "/api/orders", headers=auth | {"Idempotency-Key": "x"}, json=data
            )
            assert res.status_code == 404
        for auth, data in [(normal, regular_data), (demo, demo_data)]:
            res = await store.post(
                "/api/orders", headers=auth | {"Idempotency-Key": "x"}, json=data
            )
            assert res.status_code == 201
            order = res.json()["id"]
            path = f"/api/orders/{order}/demo-payment"
            assert (await store.post(path, headers=normal)).status_code == 404
            if auth is normal:
                assert (await store.post(path, headers=demo)).status_code == 404
            with engine.begin() as conn:
                if pickup_eta:
                    conn.execute(text("SET LOCAL tomato.pickup_eta = 'on'"))
                selected = conn.scalar(
                    text("""
                SELECT rider_id FROM nearest_free_slot(
                    :id,3000,'{}'::uuid[],false,clock_timestamp()
                )"""),
                    {"id": UUID(order)},
                )
                assert selected == (UUID(rider_id) if auth is demo else None)
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM orders WHERE customer_id=:id"), {"id": buyer.id})
            conn.execute(
                text("DELETE FROM actors WHERE id=ANY(:ids)"), {"ids": [buyer.id, cafe.id]}
            )
        engine.dispose()
