"""Smoke test against a disposable evaluation API, worker and Caddy."""

import argparse
import asyncio
import json
import os
from collections.abc import AsyncIterator
from time import monotonic
from typing import Any, NamedTuple
from uuid import UUID

from httpx import AsyncClient, Response

from tests.fleet import Fleet
from tests.reservations import audit_reservations
from tomato.config import Settings
from tomato.db import create_engine


class Frame(NamedTuple):
    name: str
    version: str | None
    data: dict[str, Any]


async def frames(response: Response) -> AsyncIterator[Frame]:
    assert response.status_code == 200, response.status_code
    assert response.headers["content-type"].startswith("text/event-stream")
    assert "no-store" in response.headers["cache-control"]
    fields: dict[str, str] = {}
    async for line in response.aiter_lines():
        if not line and fields:
            yield Frame(fields["event"], fields.get("id"), json.loads(fields["data"]))
            fields.clear()
        elif line and not line.startswith(":"):
            key, value = line.split(": ", 1)
            fields[key] = value


async def exercise(team: Fleet, other: str, outsider: UUID) -> None:
    client = team.client
    order = await team.create_order()
    url = f"/api/orders/{order}/track"
    headers = team.auth(team.customer)
    rider = team.riders[0]
    foreign = {"Authorization": "Bearer " + other}

    async def check_order(stage: str, payment: str = "PAID") -> None:
        current = await client.get(f"/api/orders/{order}", headers=headers)
        assert current.status_code == 200
        data = current.json()
        assert data["status"] == stage and data["payment_status"] == payment
        assert data["id"] == str(order) and data["total"] == 12900

    await check_order("PLACED", "PENDING")
    assert (await client.get(f"/api/orders/{order}", headers=foreign)).status_code == 403
    assert (await client.get(url, headers=foreign)).status_code == 403
    assert (await client.get(url, headers=team.auth(rider))).status_code == 403
    async with client.stream("GET", url, headers=headers) as response:
        first = await anext(frames(response))
        assert first.name == "snapshot" and first.version == "1"
        assert first.data["status"] == "PLACED" and first.data["location"] is None

    # Disconnect through payment and dispatch. Replay only the missing milestones.
    await team.pay_and_prepare(order)
    inbox = f"/api/riders/{rider}/offers"

    async def pending_for(expected: UUID) -> dict[str, str]:
        async with asyncio.timeout(15):
            while True:
                result = await client.get(inbox, headers=team.auth(rider))
                assert result.status_code == 200
                pending = result.json()["offers"]
                if pending:
                    assert len(pending) == 1 and pending[0]["order_id"] == str(expected)
                    offer: dict[str, str] = pending[0]
                    return offer
                await asyncio.sleep(0.1)

    await check_order("READY")
    owned = await pending_for(order)
    offer_id = owned["offer_id"]
    denied = team.auth(outsider)
    assert (await client.get(inbox, headers=denied)).status_code == 403
    for actor in (rider, outsider):
        path = f"/api/riders/{actor}/offers/{offer_id}/accept"
        assert (await client.post(path, headers=denied)).status_code == 403
    async with client.stream("GET", url, headers=headers | {"Last-Event-ID": "1"}) as response:
        stream = frames(response)
        for i, kind in enumerate(("PAYMENT_SUCCEEDED", "ACCEPTED", "READY", "OFFERED"), 2):
            item = await anext(stream)
            assert item.name == "milestone" and item.version == str(i)
            assert item.data["kind"] == kind and "actor_id" not in item.data
        ready = await anext(stream)
        assert ready.name == "snapshot" and ready.data["location"] is None
        assert ready.data["eta_minutes"] is None
        reply = await client.post(f"{inbox}/{offer_id}/accept", headers=team.auth(rider))
        assert reply.status_code == 200 and reply.json() == owned
        assert (await anext(stream)).data["kind"] == "ASSIGNED"
        assigned = await anext(stream)
        assert assigned.data["assigned"] and assigned.data["location"]
        for question in ("Where is my order?", "Why is it late?"):
            body = {"order_id": str(order), "question": question}
            support = await client.post("/api/support/ask", headers=headers, json=body)
            assert support.status_code == 200
            for key in ("status", "eta_minutes", "gps_stale"):
                assert support.json()[key] == assigned.data[key]
            assert str(assigned.data["eta_minutes"]) in support.json()["answer"]
            denial = await client.post("/api/support/ask", headers=foreign, json=body)
            assert denial.status_code == 403
        # The first 2 km jump must not reach the stream or consume a revision.
        held = await team.ping(rider, lat=18.58, lng=73.86, sequence=1)
        assert held.status_code == 202 and held.json()["revision"] == 1
        await asyncio.sleep(2.1)
        confirmed = await team.ping(rider, lat=18.5801, lng=73.86, sequence=2)
        assert confirmed.status_code == 200
        start = monotonic()
        moved = await anext(stream)
        print(f"GPS acknowledgement to stream read {(monotonic() - start) * 1000:.1f} ms")
        assert moved.name == "update" and moved.version is None
        assert moved.data["location_revision"] == 2
        assert moved.data["location"]["lat"] == 18.5801
        assert moved.data["eta_minutes"] > assigned.data["eta_minutes"]
        for status in ("PICKED_UP", "DELIVERED"):
            assert (await team.move(order, rider, status)).status_code == 200
            assert (await anext(stream)).data["kind"] == status
            state = (await anext(stream)).data
            assert state["status"] == status
            await check_order(status)
            if status == "PICKED_UP":
                assert state["eta_minutes"] < moved.data["eta_minutes"]
        assert state["location"] is None and state["eta_minutes"] is None
        assert await anext(stream, None) is None
    assert not state["assigned"] and state["location_received_at"] is None
    assert state["location_revision"] is None and not state["gps_stale"]
    assert (await client.get(f"/api/orders/{order}", headers=team.auth(rider))).status_code == 403
    await audit_reservations(team, completed=1)

    # The same rider must be able to take a second order on the only provisioned slot.
    another = await team.ready()
    second = await pending_for(another)
    again = await client.post(f"{inbox}/{second['offer_id']}/accept", headers=team.auth(rider))
    assert again.status_code == 200 and again.json() == second
    for stage in ("PICKED_UP", "DELIVERED"):
        assert (await team.move(another, rider, stage)).status_code == 200
    await audit_reservations(team, completed=2)
    print("Verified paid delivery, ownership, SSE replay, GPS, ETA, support and slot reuse")


async def main(url: str) -> None:
    if not Settings().enable_eval or not os.environ.get("WEBHOOK_SECRET"):
        raise RuntimeError("Use a disposable evaluation stack with a webhook secret")
    db = create_engine(Settings())
    try:
        async with AsyncClient(base_url=url, trust_env=False, timeout=15) as client:
            response = await client.post(
                "/api/eval/actors",
                json={
                    "customers": 2,
                    "restaurants": 1,
                    "riders": 1,
                    "rider_capacity": 1,
                    "near": {"lat": 18.56, "lng": 73.86},
                },
            )
            response.raise_for_status()
            data = response.json()
            # Keep this real rider outside the pickup radius throughout the scenario.
            outside = await client.post(
                "/api/eval/actors",
                json={
                    "customers": 0,
                    "restaurants": 0,
                    "riders": 1,
                    "rider_capacity": 1,
                    "near": {"lat": 19.0, "lng": 73.86},
                },
            )
            outside.raise_for_status()
            outsider = outside.json()["riders"][0]
            team = Fleet(
                client,
                db,
                UUID(data["customers"][0]["id"]),
                UUID(data["restaurants"][0]["id"]),
                [UUID(data["riders"][0]["id"])],
                {UUID(a["id"]): a["token"] for group in data.values() for a in group},
            )
            team.tokens[UUID(outsider["id"])] = outsider["token"]
            async with asyncio.timeout(45):
                await exercise(team, data["customers"][1]["token"], UUID(outsider["id"]))
    finally:
        await db.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8080")
    asyncio.run(main(parser.parse_args().url))
