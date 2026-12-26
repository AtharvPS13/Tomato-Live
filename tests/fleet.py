"""Isolated, paid orders and rider identities for PostGIS integration tests."""

import hashlib
import hmac
import json
import os
import time
from dataclasses import dataclass
from uuid import UUID, uuid4

from httpx import AsyncClient, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine


@dataclass
class Fleet:
    client: AsyncClient
    db: AsyncEngine
    customer: UUID
    restaurant: UUID
    riders: list[UUID]
    tokens: dict[UUID, str]
    signing_env: str = "WEBHOOK_SECRET"

    def auth(self, actor: UUID) -> dict[str, str]:
        return {"Authorization": "Bearer " + self.tokens[actor]}

    async def ping(self, rider: UUID, **values: object) -> Response:
        return await self.client.post(
            f"/api/riders/{rider}/location",
            headers=self.auth(rider),
            json={"lat": 18.52, "lng": 73.86} | values,
        )

    async def move(self, order: UUID, actor: UUID, status: str, **extra: str) -> Response:
        return await self.client.post(
            f"/api/orders/{order}/status",
            headers=self.auth(actor),
            json={"status": status, **extra},
        )

    async def create_order(self, *, lat: float = 18.53, lng: float = 73.87) -> UUID:
        response = await self.client.post(
            "/api/orders",
            headers=self.auth(self.customer) | {"Idempotency-Key": uuid4().hex},
            json={
                "restaurant_id": str(self.restaurant),
                "total": 12900,
                "delivery": {"lat": lat, "lng": lng},
            },
        )
        assert response.status_code == 201, f"Checkout HTTP {response.status_code}"
        return UUID(response.json()["id"])

    async def pay(self, order: UUID) -> None:
        raw = json.dumps(
            {
                "type": "payment.succeeded",
                "id": uuid4().hex,
                "data": {"order_id": str(order), "amount": 12900},
            }
        ).encode()
        ts = str(int(time.time()))
        mac = hmac.new(
            os.environ[self.signing_env].encode(), ts.encode() + b"." + raw, hashlib.sha256
        )
        paid = await self.client.post(
            "/api/payments/webhook",
            content=raw,
            headers={"X-Signature": f"t={ts},v1={mac.hexdigest()}"},
        )
        assert paid.status_code == 200, f"Webhook HTTP {paid.status_code}"

    async def pay_and_prepare(self, order: UUID) -> None:
        await self.pay(order)
        for stage in ("ACCEPTED", "READY"):
            result = await self.move(order, self.restaurant, stage)
            assert result.status_code == 200, f"{stage} HTTP {result.status_code}"

    async def ready(self) -> UUID:
        order = await self.create_order()
        await self.pay_and_prepare(order)
        return order

    async def execute(self, sql: str, **params: object) -> None:
        async with self.db.begin() as conn:
            await conn.execute(text(sql), params)

    async def value(self, sql: str, **params: object) -> object:
        async with self.db.connect() as conn:
            return await conn.scalar(text(sql), params)
