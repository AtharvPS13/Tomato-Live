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
from tomato.config import Settings
from tomato.db import create_engine


class Frame(NamedTuple):
    name: str
    version: str | None
    data: dict[str, Any]


async def frames(response: Response) -> AsyncIterator[Frame]:
    assert response.status_code == 200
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


async def exercise(team: Fleet, other: str) -> None:
    client = team.client
    order = await team.create_order()
    url = f"/api/orders/{order}/track"
    headers = team.auth(team.customer)
    rider = team.riders[0]
    assert (await client.get(url, headers={"Authorization": "Bearer " + other})).status_code == 403
    assert (await client.get(url, headers=team.auth(rider))).status_code == 403
    async with client.stream("GET", url, headers=headers) as response:
        first = await anext(frames(response))
        assert first.name == "snapshot" and first.version == "1"
        assert first.data["status"] == "PLACED" and first.data["location"] is None

    # Disconnect through payment and dispatch. Replay only the missing milestones.
    await team.pay_and_prepare(order)
    inbox = f"/api/riders/{rider}/offers"
    async with asyncio.timeout(15):
        while True:
            result = await client.get(inbox, headers=team.auth(rider))
            pending = result.json()["offers"]
            if pending:
                break
            await asyncio.sleep(0.1)
    assert pending[0]["order_id"] == str(order)
    async with client.stream("GET", url, headers=headers | {"Last-Event-ID": "1"}) as response:
        stream = frames(response)
        for i, kind in enumerate(("PAYMENT_SUCCEEDED", "ACCEPTED", "READY", "OFFERED"), 2):
            item = await anext(stream)
            assert item.name == "milestone" and item.version == str(i)
            assert item.data["kind"] == kind and "actor_id" not in item.data
        ready = await anext(stream)
        assert ready.name == "snapshot" and ready.data["location"] is None
        assert ready.data["eta_minutes"] is None
        reply = await client.post(
            f"{inbox}/{pending[0]['offer_id']}/accept", headers=team.auth(rider)
        )
        assert reply.status_code == 200
        assert (await anext(stream)).data["kind"] == "ASSIGNED"
        assigned = await anext(stream)
        assert assigned.data["assigned"] and assigned.data["location"]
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
            if status == "PICKED_UP":
                assert state["eta_minutes"] < moved.data["eta_minutes"]
        assert state["location"] is None and state["eta_minutes"] is None
        assert await anext(stream, None) is None
    print("Verified SSE ownership, replay, assignment, GPS, ETA, delivery and stream closure")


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
            team = Fleet(
                client,
                db,
                UUID(data["customers"][0]["id"]),
                UUID(data["restaurants"][0]["id"]),
                [UUID(data["riders"][0]["id"])],
                {UUID(a["id"]): a["token"] for group in data.values() for a in group},
            )
            async with asyncio.timeout(45):
                await exercise(team, data["customers"][1]["token"])
    finally:
        await db.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8080")
    asyncio.run(main(parser.parse_args().url))
