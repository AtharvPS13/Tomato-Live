import asyncio
import hashlib
import hmac
import json
import os
import secrets
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import Connection, create_engine, text

from tomato.config import Settings

PATH = "/api/payments/webhook"
pytestmark = pytest.mark.anyio


@pytest.fixture(autouse=True)
def signing_secret(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> str:
    value: str = getattr(request, "param", secrets.token_hex(32))
    monkeypatch.setenv("WEBHOOK_SECRET", value)
    monkeypatch.setenv("WEBHOOK_TOLERANCE_SECONDS", "300")
    return value


def message(order: str, event: str, amount: object = 12900) -> bytes:
    return json.dumps(
        {"type": "payment.succeeded", "id": event, "data": {"order_id": order, "amount": amount}},
        indent=2,
    ).encode()


def signature(body: bytes, secret: str, offset: int = 0) -> str:
    timestamp = str(int(time.time()) + offset)
    mac = hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256)
    return f"t={timestamp},v1={mac.hexdigest()}"


@pytest.mark.parametrize("signing_secret", [""], indirect=True)
async def test_missing_webhook_secret(client: AsyncClient, signing_secret: str) -> None:
    raw = message(str(uuid4()), uuid4().hex)
    response = await client.post(
        PATH, content=raw, headers={"X-Signature": signature(raw, signing_secret)}
    )
    assert response.status_code == 503


async def test_signature_required_before_parsing(client: AsyncClient, signing_secret: str) -> None:
    raw = b"not json"
    good = signature(raw, signing_secret)
    for value in [
        "",
        "t=wrong,v1=a",
        signature(raw, "wrong-key"),
        good + ",v1=extra",
        signature(raw, signing_secret, -320),
        signature(raw, signing_secret, 320),
    ]:
        response = await client.post(PATH, content=raw, headers={"X-Signature": value})
        assert response.status_code == 401
        assert "not json" not in response.text
    assert (await client.post(PATH, content=raw)).status_code == 401
    duplicate = await client.post(PATH, content=raw, headers=[("X-Signature", good)] * 2)
    assert duplicate.status_code == 401
    invalid = await client.post(PATH, content=raw, headers={"X-Signature": good})
    assert invalid.status_code == 422


async def test_invalid_headers_rejected_before_reading_body(
    client: AsyncClient, signing_secret: str
) -> None:
    async def body() -> AsyncIterator[bytes]:
        pytest.fail("Rejected request body was read")
        yield b""

    for header in ("malformed", signature(b"", signing_secret, -320)):
        response = await client.post(PATH, content=body(), headers={"X-Signature": header})
        assert response.status_code == 401
    for length, expected in (("invalid", 400), ("-1", 400), ("65537", 413)):
        headers = {"X-Signature": signature(b"", signing_secret), "Content-Length": length}
        response = await client.post(PATH, content=body(), headers=headers)
        assert response.status_code == expected


async def test_timestamp_expires_during_upload(
    client: AsyncClient, signing_secret: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = b"{}"
    headers = {"X-Signature": signature(raw, signing_secret)}
    expired = time.time() + 320

    async def delayed_body() -> AsyncIterator[bytes]:
        monkeypatch.setattr(time, "time", lambda: expired)
        yield raw

    response = await client.post(PATH, content=delayed_body(), headers=headers)
    assert response.status_code == 401


@pytest.mark.parametrize("declared", [None, "1"])
async def test_stop_at_first_oversized_chunk(
    client: AsyncClient, signing_secret: str, declared: str | None
) -> None:
    async def body() -> AsyncIterator[bytes]:
        yield b"a" * 65536
        yield b"b"
        pytest.fail("Read past the size limit")

    headers = {"X-Signature": signature(b"", signing_secret)}
    if declared is not None:
        headers["Content-Length"] = declared
    response = await client.post(PATH, content=body(), headers=headers)
    assert response.status_code == 413


@pytest.mark.parametrize("amount", [True, 0, -1, 12900.0, "12900", 2**63])
async def test_amount_must_be_integer_minor_units(
    client: AsyncClient, signing_secret: str, amount: object
) -> None:
    raw = message(str(uuid4()), uuid4().hex, amount)
    response = await client.post(
        PATH, content=raw, headers={"X-Signature": signature(raw, signing_secret)}
    )
    assert response.status_code == 422


@dataclass
class Checkout:
    http: AsyncClient
    conn: Connection
    customer: str
    restaurant: str
    restaurant_id: str
    secret: str

    async def order(self) -> str:
        response = await self.http.post(
            "/api/orders",
            headers={"Authorization": self.customer, "Idempotency-Key": uuid4().hex},
            json={
                "total": 12900,
                "restaurant_id": self.restaurant_id,
                "delivery": {"lat": 18.51, "lng": 73.87},
            },
        )
        assert response.status_code == 201
        return str(response.json()["id"])

    async def send(self, raw: bytes) -> Response:
        return await self.http.post(
            PATH,
            content=raw,
            headers={
                "X-Signature": signature(raw, self.secret),
                "Content-Type": "application/json",
            },
        )

    async def advance(self, order: str, status: str) -> Response:
        return await self.http.post(
            f"/api/orders/{order}/status",
            headers={"Authorization": self.restaurant},
            json={"status": status},
        )

    def count(self, order: str) -> int:
        return int(
            self.conn.scalar(
                text("SELECT count(*) FROM payment_events WHERE order_id=:id"), {"id": order}
            )
            or 0
        )


@pytest.fixture
async def checkout(client: AsyncClient, signing_secret: str) -> AsyncIterator[Checkout]:
    batch = (
        await client.post(
            "/api/eval/actors",
            json={
                "customers": 1,
                "restaurants": 1,
                "riders": 0,
                "rider_capacity": 1,
                "near": {"lat": 18.52, "lng": 73.86},
            },
        )
    ).json()
    customer, restaurant = batch["customers"][0], batch["restaurants"][0]
    engine = create_engine(Settings().database_url, hide_parameters=True)
    with engine.connect() as conn:
        try:
            yield Checkout(
                client,
                conn,
                "Bearer " + customer["token"],
                "Bearer " + restaurant["token"],
                restaurant["id"],
                signing_secret,
            )
        finally:
            conn.rollback()
            conn.execute(text("DELETE FROM orders WHERE customer_id=:id"), {"id": customer["id"]})
            ids = [UUID(customer["id"]), UUID(restaurant["id"])]
            conn.execute(text("DELETE FROM actors WHERE id=ANY(:ids)"), {"ids": ids})
            conn.commit()
    engine.dispose()


@pytest.mark.integration
@pytest.mark.skipif(os.environ.get("RUN_INTEGRATION") != "1", reason="requires PostGIS")
@pytest.mark.parametrize("client", [True], indirect=True)
class TestPaymentWebhook:
    async def test_signed_body_size_limit(self, checkout: Checkout) -> None:
        order = await checkout.order()
        raw = message(order, uuid4().hex).ljust(65536, b" ")
        assert (await checkout.send(raw + b" ")).status_code == 413
        assert checkout.count(order) == 0
        assert (await checkout.advance(order, "ACCEPTED")).status_code == 409

        async def chunks() -> AsyncIterator[bytes]:
            yield raw[:80]
            yield raw[80:]

        headers = {"X-Signature": signature(raw, checkout.secret)}
        result = await checkout.http.post(PATH, content=chunks(), headers=headers)
        assert result.status_code == 200
        assert result.json()["payment_status"] == "PAID"
        assert checkout.count(order) == 1

    async def test_exact_bytes_and_paid_order_to_ready(self, checkout: Checkout) -> None:
        order = await checkout.order()
        event = uuid4().hex
        raw = message(order, event)
        headers = {"X-Signature": signature(raw, checkout.secret)}
        assert (
            await checkout.http.post(PATH, content=raw + b" ", headers=headers)
        ).status_code == 401
        assert (await checkout.send(message(order, event, 12899))).status_code == 409
        assert (await checkout.send(message(str(uuid4()), event))).status_code == 404
        assert checkout.count(order) == 0
        assert (await checkout.advance(order, "ACCEPTED")).status_code == 409
        result = await checkout.send(raw)
        assert result.status_code == 200
        assert result.json() == {
            "id": order,
            "status": "PLACED",
            "total": 12900,
            "payment_status": "PAID",
            "version": 2,
        }
        assert (await checkout.send(raw)).status_code == 409
        assert (await checkout.advance(order, "ACCEPTED")).status_code == 200
        assert (await checkout.advance(order, "READY")).status_code == 200
        assert (await checkout.send(message(order, uuid4().hex))).status_code == 409
        assert checkout.count(order) == 1
        assert (
            checkout.conn.scalar(
                text("SELECT body_digest FROM payment_events WHERE event_id=:event"),
                {"event": event},
            )
            == hashlib.sha256(raw).digest()
        )
        assert (
            checkout.conn.scalar(
                text("SELECT count(*) FROM dispatch_jobs WHERE kind='match' AND order_id=:id"),
                {"id": order},
            )
            == 1
        )

    @pytest.mark.parametrize("same_id", [True, False])
    async def test_concurrent_confirmations_apply_once(
        self, checkout: Checkout, same_id: bool
    ) -> None:
        order = await checkout.order()
        event = uuid4().hex
        results = await asyncio.gather(
            *(checkout.send(message(order, event if same_id else uuid4().hex)) for _ in range(8))
        )
        assert sorted(r.status_code for r in results) == [200] + [409] * 7
        assert checkout.count(order) == 1
        assert (
            checkout.conn.scalar(
                text("""
            SELECT count(*) FROM order_events
            WHERE order_id=:id AND kind='PAYMENT_SUCCEEDED'
        """),
                {"id": order},
            )
            == 1
        )
        assert (
            checkout.conn.scalar(text("SELECT version FROM orders WHERE id=:id"), {"id": order})
            == 2
        )

    async def test_event_cannot_pay_two_orders(self, checkout: Checkout) -> None:
        first, second = await checkout.order(), await checkout.order()
        event = uuid4().hex
        responses = await asyncio.gather(
            checkout.send(message(first, event)), checkout.send(message(second, event))
        )
        assert sorted(r.status_code for r in responses) == [200, 409]
        assert checkout.count(first) + checkout.count(second) == 1
        for order, response in zip([first, second], responses, strict=True):
            result = await checkout.advance(order, "ACCEPTED")
            assert result.status_code == response.status_code

    async def test_late_payment_keeps_order_cancelled(self, checkout: Checkout) -> None:
        order = await checkout.order()
        cancelled = await checkout.http.post(
            f"/api/orders/{order}/status",
            headers={"Authorization": checkout.customer},
            json={"status": "CANCELLED", "reason": "Moved"},
        )
        assert cancelled.status_code == 200
        raw = message(order, uuid4().hex)
        result = await checkout.send(raw)
        assert result.status_code == 200 and result.json()["status"] == "CANCELLED"
        assert (await checkout.send(raw)).status_code == 409
        assert (await checkout.advance(order, "ACCEPTED")).status_code == 409
        assert checkout.conn.scalar(
            text("""
            SELECT needs_reconciliation AND outcome='RECONCILE'
            FROM orders JOIN payment_events ON orders.id=payment_events.order_id
            WHERE orders.id=:id
        """),
            {"id": order},
        )

    async def test_failed_milestone_rolls_back_payment(self, checkout: Checkout) -> None:
        order = await checkout.order()
        raw = message(order, uuid4().hex)
        conn = checkout.conn
        conn.execute(
            text("""
            INSERT INTO order_events (order_id,version,kind) VALUES (:id,2,'TEST_CONFLICT')
        """),
            {"id": order},
        )
        conn.commit()
        assert (await checkout.send(raw)).status_code == 503
        assert checkout.count(order) == 0
        assert (await checkout.advance(order, "ACCEPTED")).status_code == 409
        conn.execute(
            text("DELETE FROM order_events WHERE order_id=:id AND version=2"), {"id": order}
        )
        conn.commit()
        assert (await checkout.send(raw)).status_code == 200

    async def test_payment_racing_customer_cancellation(self, checkout: Checkout) -> None:
        order = await checkout.order()
        paid, cancelled = await asyncio.gather(
            checkout.send(message(order, uuid4().hex)),
            checkout.http.post(
                f"/api/orders/{order}/status",
                headers={"Authorization": checkout.customer},
                json={"status": "CANCELLED", "reason": "Plans changed"},
            ),
        )
        assert paid.status_code == cancelled.status_code == 200
        assert checkout.count(order) == 1
        assert checkout.conn.scalar(
            text("""
                SELECT status = 'CANCELLED' AND payment_status = 'PAID'
                    AND needs_reconciliation AND version = 3
                FROM orders WHERE id = :id
            """),
            {"id": order},
        )
        assert sorted(
            checkout.conn.scalars(
                text("SELECT kind FROM order_events WHERE order_id = :id"), {"id": order}
            )
        ) == ["CANCELLED", "PAYMENT_SUCCEEDED", "PLACED"]
