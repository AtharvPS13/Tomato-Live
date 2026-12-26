"""One synthetic order on the fixed public API. No database or admin access."""

import asyncio
import os
import secrets
import time
from uuid import uuid4

from httpx import AsyncClient, HTTPError

from tests.test_payments import message, signature
from tests.test_storefront import login
from tests.tracking_proxy import frames

HOST = "https://tomato-live-api-stul.onrender.com"


async def verify(client: AsyncClient) -> None:
    start = time.monotonic()
    async with asyncio.timeout(150):
        while True:
            try:
                response = await client.get("/health/ready")
                if response.status_code == 200 and response.json() == {"status": "ready"}:
                    break
            except HTTPError:
                pass
            await asyncio.sleep(3)
    print(f"Readiness after {time.monotonic() - start:.2f}s")
    root = await client.get("/")
    assert root.status_code == 200 and 'href="/docs"' in root.text
    assert (await client.get("/docs")).status_code == 200
    schema = (await client.get("/openapi.json")).json()["paths"]
    assert "/api/eval/actors" in schema and "/api/riders/{rider_id}/route" in schema
    await login(client, "customer")
    print("PASS API root, docs, evaluation, route endpoint and demo login")

    # Use a separate location from the demo and earlier runs.
    lat = 12.9 + secrets.randbelow(2000) / 10000
    lng = 77.5 + secrets.randbelow(2000) / 10000
    point = {"lat": lat, "lng": lng}
    created = await client.post(
        "/api/eval/actors",
        json={
            "customers": 1,
            "restaurants": 1,
            "riders": 1,
            "rider_capacity": 2,
            "near": point,
        },
    )
    created.raise_for_status()
    actors = created.json()

    def auth(group: str) -> dict[str, str]:
        return {"Authorization": "Bearer " + actors[group][0]["token"]}

    customer, kitchen, rider = map(auth, ("customers", "restaurants", "riders"))
    assert actors["riders"][0]["capacity"] == 2
    driver = "/api/riders/" + actors["riders"][0]["id"]
    assert (await client.post(driver + "/location", headers=rider, json=point)).status_code == 200
    checkout = customer | {"Idempotency-Key": uuid4().hex}
    cart = {
        "restaurant_id": actors["restaurants"][0]["id"],
        "total": 12900,
        "delivery": {"lat": lat + 0.01, "lng": lng},
    }
    placed = await client.post("/api/orders", headers=checkout, json=cart)
    assert placed.status_code == 201
    replay = await client.post("/api/orders", headers=checkout, json=cart)
    assert replay.status_code == 201 and replay.json() == placed.json()
    order = placed.json()["id"]
    path = "/api/orders/" + order
    raw = message(order, uuid4().hex)
    key = os.environ["EVAL_WEBHOOK_SECRET"]
    for signer, expected in ((secrets.token_hex(32), 401), (key, 200), (key, 409)):
        paid = await client.post(
            "/api/payments/webhook",
            content=raw,
            headers={"Content-Type": "application/json", "X-Signature": signature(raw, signer)},
        )
        assert paid.status_code == expected, f"Payment HTTP {paid.status_code}, expected {expected}"
    print("PASS actor tokens, GPS, idempotency, rejected bad signature, payment and replay")

    async def advance(stage: str, headers: dict[str, str]) -> None:
        result = await client.post(path + "/status", headers=headers, json={"status": stage})
        assert result.status_code == 200 and result.json()["status"] == stage, stage

    await advance("ACCEPTED", kitchen)
    ready = time.monotonic()
    await advance("READY", kitchen)
    inbox = driver + "/offers"
    async with asyncio.timeout(20):
        while True:
            offers = await client.get(inbox, headers=rider)
            offers.raise_for_status()
            match = next((o for o in offers.json()["offers"] if o["order_id"] == order), None)
            if match:
                break
            await asyncio.sleep(0.1)
    print(f"READY request start to offer HTTP response {time.monotonic() - ready:.3f}s (one order)")
    accept = inbox + "/" + match["offer_id"] + "/accept"
    assert (await client.post(accept, headers=rider)).status_code == 200
    await advance("PICKED_UP", rider)
    async with client.stream("GET", path + "/track", headers=customer) as response:
        stream = frames(response)
        snapshot = await anext(stream)
        assert snapshot.data["assigned"] and snapshot.data["status"] == "PICKED_UP"
        assert snapshot.data["location"] and snapshot.data["eta_minutes"] is not None
        fix = await client.post(
            driver + "/location", headers=rider, json=point | {"lat": lat + 0.0002}
        )
        assert fix.status_code == 200
        moved = await anext(stream)
        assert moved.data["location_revision"] == fix.json()["revision"]
    for question in ("Where is my order?", "Why is it late?"):
        support = await client.post(
            "/api/support/ask", headers=customer, json={"order_id": order, "question": question}
        )
        assert support.status_code == 200 and support.json()["status"] == "PICKED_UP"
        assert support.json()["answer"] and support.json()["delay_code"]
    await advance("DELIVERED", rider)
    result = await client.get(path, headers=customer)
    assert result.json()["status"] == "DELIVERED" and result.json()["payment_status"] == "PAID"
    assert (await client.get(path, headers=rider)).status_code == 403
    print("PASS offer acceptance, pickup, SSE movement, ETA, both support tools and delivery")


async def main() -> None:
    async with AsyncClient(base_url=HOST, timeout=25, trust_env=False) as client:
        await verify(client)


if __name__ == "__main__":
    asyncio.run(main())
