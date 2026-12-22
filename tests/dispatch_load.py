"""Exercise a disposable evaluation stack over HTTP, then audit lifetime reservations."""

import argparse
import asyncio
import math
import time
from dataclasses import replace
from uuid import UUID

from httpx import AsyncClient, Limits
from sqlalchemy import text

from tests.fleet import Fleet
from tomato.config import Settings
from tomato.db import create_engine


async def audit(fleet: Fleet, *, burst: bool) -> None:
    async with fleet.db.connect() as conn:
        result = await conn.execute(
            text("""
            WITH history AS (
                SELECT f.*,r.rider_capacity,
                    lead(f.offered_at) OVER (PARTITION BY f.order_id ORDER BY f.offered_at)
                        AS next_offer,
                    tstzrange(f.offered_at, f.released_at, '[)') AS span
                FROM offers f JOIN actors r ON r.id=f.rider_id
                JOIN orders o ON o.id=f.order_id WHERE o.customer_id=:customer
            )
            SELECT
              (SELECT count(*) FROM history a JOIN history b ON a.id<b.id
                 AND a.order_id=b.order_id AND a.span && b.span) AS order_overlaps,
              (SELECT count(*) FROM history a JOIN history b ON a.id<b.id
                 AND a.rider_id=b.rider_id AND a.slot_no=b.slot_no
                 AND a.span && b.span) AS slot_overlaps,
              count(*) FILTER (WHERE slot_no>rider_capacity OR slot_no<1) AS bad_slots,
              count(*) FILTER (WHERE accepted_at>=expires_at) AS late_accepts,
              count(*) FILTER (WHERE released_at IS NULL) AS live_slots,
              count(*) FILTER (WHERE state='EXPIRED') AS expired,
              percentile_cont(0.95) WITHIN GROUP (
                  ORDER BY extract(epoch FROM next_offer-expires_at)
              ) FILTER (WHERE state='EXPIRED') AS retry_p95,
              count(*) FILTER (WHERE state='COMPLETED') AS completed
            FROM history
        """),
            {"customer": fleet.customer},
        )
        counts = dict(result.mappings().one())
        expired = counts.pop("expired")
        retry_p95 = counts.pop("retry_p95")
        if expired:
            assert retry_p95 is not None
            print(f"{expired} expired offers, p95 expiry to next offer {retry_p95:.3f}s")
        print(counts, flush=True)
        assert counts.pop("completed") == 300 and not any(counts.values())
        stats = (
            await conn.execute(
                text("""
            SELECT count(*) AS delivered,
                extract(epoch FROM max(placed_at)-min(placed_at)) AS creation_span,
                extract(epoch FROM max(ready_at)-min(placed_at)) AS ready_span,
                percentile_cont(0.95) WITHIN GROUP (ORDER BY latency) AS p95_seconds,
                max(latency) AS longest_wait
            FROM (
                SELECT o.id, o.placed_at, o.ready_at,
                    extract(epoch FROM min(f.offered_at)-o.ready_at) AS latency
                FROM orders o JOIN offers f ON f.order_id=o.id
                WHERE o.customer_id=:customer AND o.status='DELIVERED' AND o.payment_status='PAID'
                GROUP BY o.id
            ) measurements
        """),
                {"customer": fleet.customer},
            )
        ).one()
        assert stats.delivered == 300
        print(f"Creation span {stats.creation_span:.2f}s, all READY in {stats.ready_span:.2f}s")
        print(
            f"Delivered {stats.delivered}, p95 READY to first offer {stats.p95_seconds:.3f}s, "
            f"max {stats.longest_wait:.3f}s"
        )
        if not burst:
            assert stats.p95_seconds < 2, "Dispatch p95 reached the 2 second limit"


async def simulate(fleet: Fleet, burst: bool) -> None:
    started = time.monotonic()
    preparation = asyncio.Semaphore(12)
    submitted: set[UUID] = set()
    accepted: dict[UUID, UUID] = {}
    delivered: set[UUID] = set()
    ready: set[UUID] = set()
    stop = asyncio.Event()

    async def orders(i: int) -> None:
        if burst:
            async with preparation:
                order = await fleet.ready()
                submitted.add(order)
        else:
            # Issue new customer requests on schedule even when the kitchen backs up.
            await asyncio.sleep(max(0, started + i * 0.4 - time.monotonic()))
            order = await customer.create_order()
            submitted.add(order)
            if len(submitted) % 50 == 0:
                print(f"{time.monotonic() - started:.1f}s: {len(submitted)} created", flush=True)
            async with preparation:
                await fleet.pay_and_prepare(order)
        ready.add(order)
        if len(ready) % 50 == 0:
            print(
                f"{time.monotonic() - started:.1f}s: {len(ready)} ready, "
                f"{len(accepted)} accepted, {len(delivered)} delivered",
                flush=True,
            )

    async def gps() -> None:
        sequence = 0
        while not stop.is_set():
            results = await asyncio.gather(
                *(
                    fleet.ping(
                        r,
                        sequence=sequence,
                        lat=18.52 + 0.005 * math.sin(i + sequence / 10),
                        lng=73.86 + 0.004 * math.cos(i + sequence / 10),
                    )
                    for i, r in enumerate(fleet.riders)
                )
            )
            # All riders start at one pin. Their first move onto the simulated
            # route may need a second sample before it becomes a trusted fix.
            failed = [
                r.status_code
                for r in results
                if r.status_code != 200
                and not (sequence == 0 and r.status_code == 202 and r.json()["revision"] == 1)
            ]
            assert not failed, f"GPS batch {sequence} failed with {failed}"
            sequence += 1
            try:
                await asyncio.wait_for(
                    stop.wait(), max(0.01, started + sequence * 5 - time.monotonic())
                )
            except TimeoutError:
                pass
        print(f"{sequence * 100} GPS writes", flush=True)

    async def poll(rider: UUID) -> None:
        path = f"/api/riders/{rider}/offers"
        headers = fleet.auth(rider)
        response = await fleet.client.get(path, headers=headers)
        assert response.status_code == 200
        for item in response.json()["offers"]:
            order = UUID(item["order_id"])
            reply = await fleet.client.post(f"{path}/{item['offer_id']}/accept", headers=headers)
            if reply.status_code == 409:
                # The poll and the subsequent POST can straddle a deadline.
                assert await fleet.value(
                    "SELECT state='EXPIRED' AND accepted_at IS NULL FROM offers WHERE id=:id",
                    id=item["offer_id"],
                )
                continue
            assert reply.status_code == 200 and reply.json() == item, reply.status_code
            assert order not in accepted
            accepted[order] = rider

    async def finish(order: UUID) -> None:
        for stage in ("PICKED_UP", "DELIVERED"):
            assert (await fleet.move(order, accepted[order], stage)).status_code == 200
        delivered.add(order)

    async def deliveries() -> None:
        while len(delivered) < 300:
            # Use the database as a read-only wakeup for the simulator. Offer contents
            # and all mutations must still go through the authenticated HTTP endpoints.
            async with fleet.db.connect() as conn:
                notified = list(
                    await conn.scalars(
                        text("""
                    SELECT DISTINCT rider_id FROM offers
                    WHERE state='PENDING' AND rider_id=ANY(:riders)
                """),
                        {"riders": fleet.riders},
                    )
                )
            await asyncio.gather(*(poll(rider) for rider in notified))
            batch = list(accepted.keys() - delivered)
            if burst and len(delivered) == 0:
                if len(ready) < 300 or len(accepted) < 200:
                    await asyncio.sleep(0.5)
                    continue
                assert len(accepted) == 200
                assert (
                    await fleet.value(
                        """
                    SELECT count(*) FROM dispatch_jobs j JOIN orders o ON o.id=j.order_id
                    WHERE o.customer_id=:c AND o.status='READY' AND j.failed_at IS NULL
                """,
                        c=fleet.customer,
                    )
                    == 100
                )
                print("200 occupied slots, 100 waiting. Releasing 20.", flush=True)
                batch = batch[:20]
            elif burst and len(delivered) == 20 and len(accepted) < 220:
                await asyncio.sleep(0.5)
                continue
            await asyncio.gather(*(finish(order) for order in batch))
            if len(delivered) < 300:
                await asyncio.sleep(0.5)
        stop.set()

    async with (
        AsyncClient(
            base_url=fleet.client.base_url,
            limits=Limits(max_connections=6),
            trust_env=False,
            timeout=30,
        ) as buyer,
        asyncio.timeout(480),
        asyncio.TaskGroup() as group,
    ):
        customer = replace(fleet, client=buyer)
        group.create_task(gps())
        group.create_task(deliveries())
        for i in range(300):
            group.create_task(orders(i))
    assert submitted == ready == delivered == accepted.keys()
    print(f"Drained in {time.monotonic() - started:.1f}s", flush=True)
    await audit(fleet, burst=burst)


async def main(url: str, burst: bool) -> None:
    settings = Settings()
    if not settings.enable_eval or not settings.webhook_secret:
        raise RuntimeError("Set ENABLE_EVAL=true and WEBHOOK_SECRET on the disposable stack")
    db = create_engine(settings)
    try:
        async with db.connect() as conn:
            if await conn.scalar(text("SELECT EXISTS(SELECT 1 FROM actors)")):
                raise RuntimeError("Use a fresh evaluation database")
        async with AsyncClient(
            base_url=url,
            limits=Limits(max_connections=18, max_keepalive_connections=18, keepalive_expiry=12),
            trust_env=False,
            timeout=30,
        ) as client:
            response = await client.post(
                "/api/eval/actors",
                json={
                    "customers": 1,
                    "restaurants": 1,
                    "riders": 100,
                    "rider_capacity": 2,
                    "near": {"lat": 18.52, "lng": 73.86},
                },
            )
            response.raise_for_status()
            data = response.json()
            tokens = {UUID(a["id"]): a["token"] for group in data.values() for a in group}
            fleet = Fleet(
                client,
                db,
                UUID(data["customers"][0]["id"]),
                UUID(data["restaurants"][0]["id"]),
                [UUID(r["id"]) for r in data["riders"]],
                tokens,
            )
            assert len(fleet.riders) == 100
            await simulate(fleet, burst)
    finally:
        await db.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8080")
    parser.add_argument("--burst", action="store_true", help="Hold 200 slots and queue 100 orders")
    args = parser.parse_args()
    asyncio.run(main(args.url, args.burst))
