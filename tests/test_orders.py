import asyncio
import os
import secrets
from collections.abc import AsyncIterator
from dataclasses import dataclass
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient, Response
from pydantic import SecretStr
from sqlalchemy import Connection, create_engine, text
from sqlalchemy.exc import IntegrityError

from tomato.accounts import Credentials, provision
from tomato.auth import Role, issue_token
from tomato.config import Settings
from tomato.evaluation import Point

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.integration,
    pytest.mark.skipif(os.environ.get("RUN_INTEGRATION") != "1", reason="requires PostGIS"),
    pytest.mark.parametrize("client", [True], indirect=True),
]


@dataclass
class Shop:
    client: AsyncClient
    db: Connection
    tokens: dict[str, str]
    ids: dict[str, UUID]

    def auth(self, who: str) -> dict[str, str]:
        return {"Authorization": "Bearer " + self.tokens[who]}

    def body(self) -> dict[str, object]:
        return {
            "restaurant_id": str(self.ids["restaurant"]),
            "delivery": {"lat": 18.51, "lng": 73.87},
            "total": 12900,
        }

    async def create(
        self, key: str = "basket", who: str = "customer", **changes: object
    ) -> Response:
        return await self.client.post(
            "/api/orders",
            json=self.body() | changes,
            headers=self.auth(who) | {"Idempotency-Key": key},
        )

    async def get(self, order: str, who: str = "customer") -> Response:
        return await self.client.get(f"/api/orders/{order}", headers=self.auth(who))

    async def move(self, order: str, who: str, status: str, **extra: str) -> Response:
        return await self.client.post(
            f"/api/orders/{order}/status", headers=self.auth(who), json={"status": status, **extra}
        )

    def pay(self, order: str) -> None:
        # Simulate the separate webhook transaction for lifecycle tests.
        self.db.execute(text("UPDATE orders SET payment_status='PAID' WHERE id=:id"), {"id": order})
        self.db.commit()

    async def ready(self, key: str = "basket") -> str:
        order = str((await self.create(key)).json()["id"])
        self.pay(order)
        for stage in ("ACCEPTED", "READY"):
            assert (await self.move(order, "restaurant", stage)).status_code == 200
        return order

    def offer(self, order: str, state: str = "ASSIGNED") -> None:
        self.db.execute(
            text("""
            INSERT INTO offers (order_id, rider_id, slot_no, state)
            VALUES (:id, :rider, 1, :state)
        """),
            {"id": order, "rider": self.ids["rider"], "state": state},
        )
        self.db.commit()

    def events(self, order: str) -> list[str]:
        return list(
            self.db.scalars(
                text("""
            SELECT kind FROM order_events WHERE order_id=:id ORDER BY version
        """),
                {"id": order},
            )
        )


@pytest.fixture
async def shop(client: AsyncClient) -> AsyncIterator[Shop]:
    batch = (
        await client.post(
            "/api/eval/actors",
            json={
                "customers": 2,
                "restaurants": 2,
                "riders": 2,
                "rider_capacity": 1,
                "near": {"lat": 18.52, "lng": 73.86},
            },
        )
    ).json()
    actors = {
        name[:-1] + suffix: group[i]
        for name, group in batch.items()
        for i, suffix in enumerate(("", "2"))
    }
    engine = create_engine(Settings().database_url, hide_parameters=True)
    with engine.connect() as db:
        admin = provision(
            db,
            Role.ADMIN,
            Credentials(username=uuid4().hex, password=SecretStr(secrets.token_hex(16))),
        )
        db.commit()
        actors["admin"] = {
            "id": str(admin.id),
            "token": issue_token(admin, SecretStr(os.environ["JWT_SECRET"])),
        }
        ids = {name: UUID(item["id"]) for name, item in actors.items()}
        try:
            yield Shop(client, db, {name: item["token"] for name, item in actors.items()}, ids)
        finally:
            db.rollback()
            db.execute(
                text("DELETE FROM orders WHERE customer_id = ANY(:ids)"),
                {"ids": list(ids.values())},
            )
            db.execute(text("DELETE FROM actors WHERE id = ANY(:ids)"), {"ids": list(ids.values())})
            db.commit()
    engine.dispose()


async def test_simultaneous_retries_and_original_response(shop: Shop) -> None:
    results = await asyncio.gather(*(shop.create() for _ in range(8)))
    original = results[0].json()
    assert all(r.status_code == 201 and r.json() == original for r in results)
    order = original["id"]
    assert original["status"] == "PLACED" and original["total"] == 12900
    assert original["payment_status"] == "PENDING"
    assert shop.events(order) == ["PLACED"]
    assert (
        shop.db.scalar(
            text("SELECT count(*) FROM orders WHERE customer_id=:id"), {"id": shop.ids["customer"]}
        )
        == 1
    )
    assert (await shop.create(total=12901)).status_code == 409
    assert (await shop.create(who="customer2")).json()["id"] != order
    shop.pay(order)
    assert (await shop.move(order, "restaurant", "ACCEPTED")).status_code == 200
    retry = await shop.create(delivery={"lng": 73.870, "lat": 18.510})
    assert retry.status_code == 201 and retry.json() == original
    assert (await shop.get(order)).json()["status"] == "ACCEPTED"


async def test_different_inputs_race_for_one_key(shop: Shop) -> None:
    pair = await asyncio.gather(shop.create(), shop.create(total=5))
    assert sorted(r.status_code for r in pair) == [201, 409]
    winner = next(r.json() for r in pair if r.status_code == 201)
    assert (await shop.create(total=winner["total"])).json() == winner


async def test_bad_input_and_unavailable_restaurant_do_not_consume_key(shop: Shop) -> None:
    for who in ("rider", "restaurant", "admin"):
        assert (await shop.create(who=who)).status_code == 403
    for headers in ({}, {"Idempotency-Key": ""}, {"Idempotency-Key": "a" * 256}):
        response = await shop.client.post(
            "/api/orders", headers=shop.auth("customer") | headers, json=shop.body()
        )
        assert response.status_code == 422
    for value in (0, -1, True, 1.5, "10", 2**63):
        assert (await shop.create(total=value)).status_code == 422
    assert (await shop.create(delivery={"lat": 91, "lng": 0})).status_code == 422
    assert (await shop.create(customer_id=str(shop.ids["customer2"]))).status_code == 422
    assert (await shop.create(restaurant_id=str(shop.ids["rider"]))).status_code == 404
    assert (await shop.create()).status_code == 201


async def test_pickup_pin_is_snapshotted(shop: Shop) -> None:
    restaurant = provision(
        shop.db,
        Role.RESTAURANT,
        Credentials(username=uuid4().hex, password=SecretStr(secrets.token_hex(16))),
        pickup=Point(lat=18.6, lng=73.9),
    )
    customer = provision(
        shop.db,
        Role.CUSTOMER,
        Credentials(username=uuid4().hex, password=SecretStr(secrets.token_hex(16))),
    )
    shop.ids["console"] = restaurant.id
    shop.ids["buyer"] = customer.id
    shop.tokens["buyer"] = issue_token(customer, SecretStr(os.environ["JWT_SECRET"]))
    shop.db.commit()
    response = await shop.create(who="buyer", restaurant_id=str(restaurant.id))
    assert response.status_code == 201
    order = response.json()["id"]
    shop.db.execute(text("UPDATE actors SET origin=NULL WHERE id=:id"), {"id": restaurant.id})
    shop.db.commit()
    points = shop.db.execute(
        text("""
        SELECT ST_X(pickup::geometry), ST_Y(pickup::geometry),
               ST_X(dropoff::geometry), ST_Y(dropoff::geometry) FROM orders WHERE id=:id
    """),
        {"id": order},
    ).one()
    assert tuple(points) == (73.9, 18.6, 73.87, 18.51)


async def test_access_payment_and_transition_guards(shop: Shop) -> None:
    order = (await shop.create()).json()["id"]
    assert (await shop.get(str(uuid4()))).status_code == 404
    for who in ("customer2", "restaurant2", "rider"):
        assert (await shop.get(order, who)).status_code == 403
    for who in ("restaurant", "customer", "admin"):
        assert (await shop.get(order, who)).status_code == 200
    for who in ("customer", "restaurant2", "admin", "rider"):
        assert (await shop.move(order, who, "ACCEPTED")).status_code == 403
    assert (await shop.move(order, "restaurant", "ACCEPTED")).status_code == 409
    shop.pay(order)
    assert (await shop.move(order, "restaurant", "READY")).status_code == 409
    assert (await shop.move(order, "rider", "PICKED_UP")).status_code == 403
    assert shop.events(order) == ["PLACED"]
    assert (await shop.move(order, "restaurant", "ACCEPTED")).status_code == 200
    assert (
        await shop.move(order, "customer", "CANCELLED", reason="Changed plans")
    ).status_code == 409
    assert (await shop.move(order, "restaurant2", "READY")).status_code == 403
    pair = await asyncio.gather(*(shop.move(order, "restaurant", "READY") for _ in range(2)))
    assert sorted(r.status_code for r in pair) == [200, 409]
    assert (await shop.move(order, "rider", "PICKED_UP")).status_code == 403
    assert (
        shop.db.scalar(
            text("SELECT count(*) FROM dispatch_jobs WHERE order_id=:id AND kind='match'"),
            {"id": order},
        )
        == 1
    )
    assert shop.events(order) == ["PLACED", "ACCEPTED", "READY"]


async def test_unassigned_rider_cannot_infer_stage(shop: Shop) -> None:
    async def denied(order: str) -> None:
        assert (await shop.get(order, "rider2")).status_code == 403
        for status in ("PICKED_UP", "DELIVERED"):
            response = await shop.move(order, "rider2", status)
            assert response.status_code == 403
            error = response.json()["error"]
            assert (error["code"], error["message"]) == ("FORBIDDEN", "Access denied")

    await denied(str(uuid4()))
    order = (await shop.create()).json()["id"]
    await denied(order)
    shop.pay(order)
    for status in ("ACCEPTED", "READY"):
        assert (await shop.move(order, "restaurant", status)).status_code == 200
        await denied(order)
    shop.offer(order)
    await denied(order)
    for status in ("PICKED_UP", "DELIVERED"):
        assert (await shop.move(order, "rider", status)).status_code == 200
        await denied(order)
    assert shop.events(order) == ["PLACED", "ACCEPTED", "READY", "PICKED_UP", "DELIVERED"]


async def test_failed_enqueue_rolls_back_ready(shop: Shop) -> None:
    order = (await shop.create()).json()["id"]
    shop.pay(order)
    await shop.move(order, "restaurant", "ACCEPTED")
    shop.db.execute(
        text("INSERT INTO dispatch_jobs(kind,order_id) VALUES ('match', :id)"), {"id": order}
    )
    shop.db.commit()
    assert (await shop.move(order, "restaurant", "READY")).status_code == 503
    assert (await shop.get(order)).json()["status"] == "ACCEPTED"
    assert shop.events(order) == ["PLACED", "ACCEPTED"]


async def test_pickup_holds_the_slot_until_delivery(shop: Shop) -> None:
    order = await shop.ready()
    shop.offer(order)
    assert (await shop.get(order, "rider")).status_code == 200
    assert (await shop.move(order, "rider2", "PICKED_UP")).status_code == 403
    assert (await shop.move(order, "rider", "DELIVERED")).status_code == 409
    assert (await shop.move(order, "rider", "PICKED_UP")).status_code == 200
    assert (await shop.move(order, "admin", "CANCELLED", reason="late")).status_code == 409
    second = await shop.ready("second")
    with pytest.raises(IntegrityError, match="one_live_offer_per_slot"):
        shop.offer(second)
    shop.db.rollback()
    assert (await shop.move(order, "rider2", "DELIVERED")).status_code == 403
    assert (await shop.move(order, "rider", "DELIVERED")).status_code == 200
    assert (await shop.move(order, "rider", "DELIVERED")).status_code == 403
    shop.offer(second)
    assert shop.events(order) == ["PLACED", "ACCEPTED", "READY", "PICKED_UP", "DELIVERED"]
    assert shop.db.scalar(
        text("""
        SELECT placed_at <= accepted_at AND accepted_at <= ready_at
           AND ready_at <= picked_up_at AND picked_up_at <= delivered_at
        FROM orders WHERE id=:id
    """),
        {"id": order},
    )
    assert (
        shop.db.scalar(text("SELECT state FROM offers WHERE order_id=:id"), {"id": order})
        == "COMPLETED"
    )


async def test_null_in_reason_does_not_cancel_or_free_slot(shop: Shop) -> None:
    order = await shop.ready()
    shop.offer(order)
    response = await shop.move(order, "restaurant", "CANCELLED", reason="Closing\x00early")
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "INVALID_INPUT"
    assert "Closing" not in response.text
    assert shop.events(order) == ["PLACED", "ACCEPTED", "READY"]
    assert (await shop.move(order, "rider", "PICKED_UP")).status_code == 200


async def test_customer_cancellation(shop: Shop) -> None:
    order = (await shop.create()).json()["id"]
    for who in ("customer2", "restaurant2", "rider"):
        assert (await shop.move(order, who, "CANCELLED", reason="test")).status_code == 403
    assert (await shop.move(order, "customer", "CANCELLED")).status_code == 422
    assert (await shop.move(order, "customer", "CANCELLED", reason="  ")).status_code == 422
    assert (await shop.move(order, "customer", "CANCELLED", reason="test")).status_code == 200
    assert (await shop.move(order, "restaurant", "ACCEPTED")).status_code == 409
    assert not shop.db.scalar(
        text("SELECT needs_reconciliation FROM orders WHERE id=:id"), {"id": order}
    )


@pytest.mark.parametrize("who,state", [("admin", "PENDING"), ("restaurant", "ASSIGNED")])
async def test_cancel_releases_reservation(shop: Shop, who: str, state: str) -> None:
    order = await shop.ready()
    shop.offer(order, state)
    if state == "PENDING":
        assert (await shop.get(order, "rider")).status_code == 403
        assert (await shop.move(order, "rider", "PICKED_UP")).status_code == 403
    result = await shop.move(order, who, "CANCELLED", reason="Closed early")
    assert result.status_code == 200
    assert (await shop.move(order, "rider", "PICKED_UP")).status_code == 403
    assert shop.db.scalar(
        text("""
        SELECT needs_reconciliation AND cancelled_at IS NOT NULL
           AND cancellation_reason='Closed early'
           AND state='REVOKED' AND released_at IS NOT NULL
        FROM orders JOIN offers ON orders.id=offers.order_id WHERE orders.id=:id
    """),
        {"id": order},
    )
    shop.offer(await shop.ready("next"))


async def test_cancellation_and_pickup_have_one_winner(shop: Shop) -> None:
    order = await shop.ready()
    shop.offer(order)
    pickup, cancel = await asyncio.gather(
        shop.move(order, "rider", "PICKED_UP"),
        shop.move(order, "restaurant", "CANCELLED", reason="Closed early"),
    )
    # An earlier cancellation revokes the rider's permission to pick up the order.
    assert (pickup.status_code, cancel.status_code) in {(200, 409), (403, 200)}
    expected = "PICKED_UP" if pickup.status_code == 200 else "CANCELLED"
    assert (await shop.get(order)).json()["status"] == expected
    assert shop.events(order) == ["PLACED", "ACCEPTED", "READY", expected]
    assert shop.db.scalar(text("SELECT state FROM offers WHERE order_id=:id"), {"id": order}) == (
        "ASSIGNED" if expected == "PICKED_UP" else "REVOKED"
    )


async def test_failed_transition_rolls_back_slot_and_milestone(shop: Shop) -> None:
    order = await shop.ready()
    shop.offer(order)
    assert (await shop.move(order, "rider", "PICKED_UP")).status_code == 200
    # A fault after the slot release must roll the entire transition back.
    shop.db.execute(
        text("""
            INSERT INTO order_events(order_id,version,kind)
            SELECT id,version+1,'TEST_CONFLICT' FROM orders WHERE id=:id
        """),
        {"id": order},
    )
    shop.db.commit()
    assert (await shop.move(order, "rider", "DELIVERED")).status_code == 503
    assert shop.db.scalar(
        text("""
            SELECT o.status='PICKED_UP' AND o.delivered_at IS NULL
               AND f.state='ASSIGNED' AND f.released_at IS NULL
            FROM orders o JOIN offers f ON o.id=f.order_id WHERE o.id=:id
        """),
        {"id": order},
    )
    shop.db.execute(
        text("DELETE FROM order_events WHERE order_id=:id AND kind='TEST_CONFLICT'"),
        {"id": order},
    )
    shop.db.commit()
    assert (await shop.move(order, "rider", "DELIVERED")).status_code == 200
    assert shop.events(order).count("DELIVERED") == 1


async def test_transition_function_is_restricted_to_application_role(shop: Shop) -> None:
    assert shop.db.scalar(
        text("""
            SELECT count(*)=2 AND bool_and(
                NOT p.prosecdef AND has_function_privilege(current_user,p.oid,'EXECUTE')
                AND NOT EXISTS (
                    SELECT FROM aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
                    WHERE a.grantee=0 AND a.privilege_type='EXECUTE'
                )
            )
            FROM pg_proc p
            WHERE p.oid IN (
                'transition_order(uuid,uuid,text,boolean,text,text)'::regprocedure,
                'resolve_offer(uuid,uuid)'::regprocedure
            )
        """)
    )
    order = str((await shop.create()).json()["id"])
    shop.pay(order)
    for role, enabled in [("customer", True), ("restaurant", False)]:
        result = shop.db.scalar(
            text("""
                SELECT transition_order(:id,:actor,:role,:enabled,'ACCEPTED',NULL)
            """),
            {"id": order, "actor": shop.ids["restaurant"], "role": role, "enabled": enabled},
        )
        assert result == {"error": "credentials"}
    assert shop.events(order) == ["PLACED"]


async def test_replay_checks_customer_even_after_restaurant_closes(shop: Shop) -> None:
    original = await shop.create()
    assert original.status_code == 201
    disable = text("UPDATE actors SET enabled=false WHERE id=:id")
    shop.db.execute(disable, {"id": shop.ids["restaurant"]})
    shop.db.commit()
    assert (await shop.create()).json() == original.json()
    assert (await shop.create(total=1)).status_code == 409
    assert (await shop.create("new")).status_code == 404
    shop.db.execute(disable, {"id": shop.ids["customer"]})
    shop.db.commit()
    assert (await shop.create()).status_code == 401
    assert (await shop.create("new")).status_code == 401
    assert shop.events(original.json()["id"]) == ["PLACED"]


async def test_assignments_are_private_and_follow_the_active_reservation(shop: Shop) -> None:
    path = f"/api/riders/{shop.ids['rider']}/assignments"
    for who in ("customer", "restaurant", "rider2"):
        assert (await shop.client.get(path, headers=shop.auth(who))).status_code == 403
    order = await shop.ready()
    assert (await shop.client.get(path, headers=shop.auth("rider"))).json() == []
    shop.offer(order)
    for status, target in (("READY", "PICKED_UP"), ("PICKED_UP", "DELIVERED")):
        result = await shop.client.get(path, headers=shop.auth("rider"))
        assert result.headers["cache-control"] == "private, no-store"
        assert result.json() == [{"id": order, "status": status, "restaurant": None}]
        assert (await shop.move(order, "rider", target)).status_code == 200
    assert (await shop.client.get(path, headers=shop.auth("rider"))).json() == []


async def test_fixed_pin_only_during_the_assigned_delivery_leg(shop: Shop) -> None:
    order = await shop.ready()
    rider = shop.ids["rider"]
    path = f"/api/riders/{rider}/assignments/{order}/pin"

    async def read(who: str = "rider") -> Response:
        return await shop.client.get(path, headers=shop.auth(who))

    assert (await shop.client.get(path)).status_code == 401
    missing = await read()
    assert missing.status_code == 403
    shop.offer(order)
    assert (await read()).status_code == 403
    assert (await shop.move(order, "rider", "PICKED_UP")).status_code == 200
    for who in ("customer", "restaurant", "rider2", "admin"):
        assert (await read(who)).status_code == 403
    other = path.replace(str(rider), str(shop.ids["rider2"]))
    assert (await shop.client.get(other, headers=shop.auth("rider2"))).status_code == 403
    result = await read()
    assert result.status_code == 200
    assert result.json() == shop.body()["delivery"]
    assert result.headers["cache-control"] == "private, no-store"
    assert (await shop.move(order, "rider", "DELIVERED")).status_code == 200
    assert (await read()).status_code == 403


async def test_cancelled_parcel_cannot_reveal_pin(shop: Shop) -> None:
    order = await shop.ready()
    shop.offer(order)
    assert (await shop.move(order, "restaurant", "CANCELLED", reason="Closed")).is_success
    path = f"/api/riders/{shop.ids['rider']}/assignments/{order}/pin"
    assert (await shop.client.get(path, headers=shop.auth("rider"))).status_code == 403
