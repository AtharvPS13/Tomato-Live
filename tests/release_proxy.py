"""Additional security checks on the isolated synthetic release stack."""

import asyncio
import hashlib
import hmac
import json
import os
import time
from collections.abc import AsyncIterator
from uuid import uuid4

import httpx

from tests.tracking_proxy import frames
from tomato.config import Settings


async def chunks(body: bytes) -> AsyncIterator[bytes]:
    for i in range(0, len(body), 4096):
        yield body[i : i + 4096]


def signed(payload: bytes, age: int = 0) -> dict[str, str]:
    ts = str(int(time.time()) - age)
    mac = hmac.new(
        os.environ["WEBHOOK_SECRET"].encode(), ts.encode() + b"." + payload, hashlib.sha256
    ).hexdigest()
    return {"X-Signature": f"t={ts},v1={mac}"}


async def main() -> None:
    settings = Settings()
    if not settings.enable_eval or not settings.webhook_secret:
        raise RuntimeError("Isolated evaluation stack required")
    origin = os.environ.get("WEB_ORIGINS") or "http://localhost:5173"
    origin = origin.split(",")[0]
    async with httpx.AsyncClient(
        base_url=os.environ["API_BASE"], trust_env=False, timeout=15
    ) as client:
        for path in ("/docs", "/openapi.json", "/health/live", "/health/ready"):
            assert (await client.get(path)).status_code == 200
        for path in ("/metrics", "/metrics/", "/metrics-private", "/%6detrics"):
            assert (await client.get(path)).status_code == 404
        headers = {
            "Origin": origin,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": (
                "Authorization,Content-Type,Idempotency-Key,Last-Event-ID,Accept"
            ),
        }
        preflight = await client.options("/api/orders", headers=headers)
        assert (
            preflight.status_code == 200
            and preflight.headers["Access-Control-Allow-Origin"] == origin
        )
        denied = await client.get("/health/live", headers={"Origin": "https://unknown.invalid"})
        assert "Access-Control-Allow-Origin" not in denied.headers
        data = (
            await client.post(
                "/api/eval/actors",
                json={
                    "customers": 2,
                    "riders": 1,
                    "restaurants": 1,
                    "near": {"lat": 19.11, "lng": 72.85},
                    "rider_capacity": 1,
                },
            )
        ).json()

        def auth(who: str, i: int = 0) -> dict[str, str]:
            return {"Authorization": "Bearer " + data[who][i]["token"], "Origin": origin}

        async def order(i: int) -> str:
            headers = auth("customers", i) | {"Idempotency-Key": uuid4().hex}
            payload = {
                "restaurant_id": data["restaurants"][0]["id"],
                "total": 12900,
                "delivery": {"lat": 19.13, "lng": 72.86},
            }
            first = await client.post("/api/orders", headers=headers, json=payload)
            repeat = await client.post("/api/orders", headers=headers, json=payload)
            assert first.status_code == repeat.status_code == 201 and first.json() == repeat.json()
            assert repeat.headers["Access-Control-Allow-Origin"] == origin
            return str(first.json()["id"])

        oid = await order(0)
        path = f"/api/orders/{oid}"
        denied = await client.get(path, headers=auth("customers", 1))
        assert denied.status_code == 403 and denied.headers["Access-Control-Allow-Origin"] == origin
        raw = (
            json.dumps(
                {
                    "type": "payment.succeeded",
                    "id": uuid4().hex,
                    "data": {"order_id": oid, "amount": 12900},
                },
                indent=2,
            ).encode()
            + b"\n"
        )
        raw = raw.ljust(65536)
        url = "/api/payments/webhook"
        for payload, signature in ((raw[:-1] + b"\t", signed(raw)), (raw, signed(raw, 600))):
            assert (await client.post(url, headers=signature, content=payload)).status_code == 401
        over = raw + b" "
        for body in (over, chunks(over)):
            result = await client.post(url, headers=signed(over), content=body)
            assert result.status_code == 413, result.status_code
        assert (await client.post(url, headers=signed(raw), content=chunks(raw))).status_code == 200
        assert (await client.post(url, headers=signed(raw), content=raw)).status_code == 409
        print("Signed 65536-byte stream, replay, stale, tamper and both 413 cases passed")

        async with client.stream(
            "GET", path + "/track", headers=auth("customers") | {"Last-Event-ID": "1"}
        ) as stream:
            assert stream.headers["Access-Control-Allow-Origin"] == origin
            events = frames(stream)
            assert (await anext(events)).name == "milestone"
            assert (await anext(events)).name == "snapshot"
            cancel = await client.post(
                path + "/status",
                headers=auth("customers"),
                json={"status": "CANCELLED", "reason": "Synthetic cancellation"},
            )
            assert cancel.status_code == 200, cancel.status_code
            terminal = [event async for event in events][-1].data
            assert terminal["status"] == "CANCELLED" and terminal["location"] is None
        fix = f"/api/riders/{data['riders'][0]['id']}/location"
        for code in (200, 409):
            ping = await client.post(
                fix, headers=auth("riders"), json={"lat": 19.11, "lng": 72.85, "sequence": 42}
            )
            assert ping.status_code == code
        if settings.enable_rate_limits:
            for i in range(11):
                attempt = await client.post(
                    "/api/auth/login",
                    json={"username": "absent", "password": "x"},
                    headers={
                        "X-Tomato-Client-IP": f"192.0.2.{i + 1}",
                        "X-Forwarded-For": f"192.0.2.{i + 1}",
                    },
                )
                assert attempt.status_code == (429 if i == 10 else 401)
            cases = [(0, oid)] * 6 + [(1, await order(1))]
            for index, (i, order_id) in enumerate(cases):
                result = await client.post(
                    "/api/support/ask",
                    headers=auth("customers", i),
                    json={"order_id": order_id, "question": "Where is my order?"},
                )
                assert result.status_code == (429 if index == 5 else 200)
                if result.status_code == 429:
                    assert i == 0 and int(result.headers["Retry-After"]) > 0
                    assert "Retry-After" in result.headers["Access-Control-Expose-Headers"]
                    assert result.headers["Access-Control-Allow-Origin"] == origin
                else:
                    assert result.status_code == 200
        print("PASS public paths, checkout, CORS, cancellation, GPS, customer scopes")


if __name__ == "__main__":
    asyncio.run(main())
