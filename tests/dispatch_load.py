"""Exercise a disposable evaluation stack over HTTP, then audit lifetime reservations."""

import argparse
import asyncio
import math
import os
import time
from dataclasses import replace
from uuid import UUID

from httpx import AsyncClient, Limits, Response
from sqlalchemy import text

from tests.fleet import Fleet
from tests.reservations import audit_reservations
from tests.tracking_proxy import frames
from tomato.auth import Actor, Role, issue_token
from tomato.config import Settings
from tomato.db import create_engine


async def audit(fleet: Fleet, *, burst: bool, orders: int) -> None:
    await audit_reservations(fleet, completed=orders)
    async with fleet.db.connect() as conn:
        stats = (
            await conn.execute(
                text("""
            SELECT count(*) AS delivered,
                extract(epoch FROM max(placed_at)-min(placed_at)) AS creation_span,
                extract(epoch FROM max(ready_at)-min(placed_at)) AS ready_span,
                percentile_cont(0.95) WITHIN GROUP (ORDER BY latency) AS p95_seconds,
                percentile_cont(0.99) WITHIN GROUP (ORDER BY latency) AS p99_seconds,
                max(latency) AS longest_wait,
                count(*) FILTER (WHERE latency >= 2) AS at_or_above_two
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
        assert stats.delivered == orders
        print(f"Creation span {stats.creation_span:.2f}s, all READY in {stats.ready_span:.2f}s")
        print(
            f"Delivered {stats.delivered}, p95 READY to first offer {stats.p95_seconds:.3f}s, "
            f"p99 {stats.p99_seconds:.3f}s, max {stats.longest_wait:.3f}s, "
            f"orders at or above 2s={stats.at_or_above_two}"
        )
        if not burst:
            assert stats.p95_seconds < 2, "Dispatch p95 reached the 2 second limit"


async def simulate(
    fleet: Fleet,
    burst: bool,
    support_burst: bool,
    mixed: bool,
    slow_fleet: bool,
    handoff: bool,
    admin_headers: dict[str, str] | None,
    count: int,
) -> None:
    check_routes = (
        mixed
        and "/api/riders/{rider_id}/route"
        in (await fleet.client.get("/openapi.json")).json()["paths"]
    )

    all_features = os.environ.get("FINAL_LOAD_ALL") == "true"
    if all_features:
        assert check_routes and handoff and admin_headers is not None

    def angle(i: int, step: int) -> float:
        # Quarter pace on alternate trajectories produces sustained slow samples.
        return i + step / (40 if slow_fleet and i % 2 else 10)

    async def ping_batch(step: int, sequence: int) -> list[Response]:
        return list(
            await asyncio.gather(
                *(
                    fleet.ping(
                        rider,
                        sequence=sequence,
                        lat=18.52 + 0.005 * math.sin(angle(i, step)),
                        lng=73.86 + 0.004 * math.cos(angle(i, step)),
                    )
                    for i, rider in enumerate(fleet.riders)
                )
            )
        )

    # Fixtures start at the pickup pin. Establish the same starting positions as
    # the timed route, without relying on the next burst to confirm large jumps.
    initial = await ping_batch(step=0, sequence=0)
    assert all(
        response.status_code == 200
        or (response.status_code == 202 and response.json()["revision"] == 1)
        for response in initial
    ), f"Initial GPS fixes returned {[response.status_code for response in initial]}"
    if any(response.status_code == 202 for response in initial):
        # Measure the confirmation delay from the last received response. A slow
        # first batch can finish after the nominal time of the next batch.
        await asyncio.sleep(2)
        confirmed = await ping_batch(step=0, sequence=1)
        failed = [response.status_code for response in confirmed if response.status_code != 200]
        assert not failed, f"GPS warmup confirmation failed with {failed}"

    candidates = 0
    formed: set[tuple[UUID, UUID]] = set()
    savings: list[float] = []
    extras: list[float] = []
    started = time.monotonic()
    preparation = asyncio.Semaphore(12)
    first_seen: dict[UUID, float] = {}
    first_request: dict[UUID, float] = {}
    submitted: set[UUID] = set()
    accepted: dict[UUID, UUID] = {}
    delivered: set[UUID] = set()
    ready: set[UUID] = set()
    stop = asyncio.Event()

    terminals: set[UUID] = set()
    resets = early_closes = 0

    async def observe(order: UUID) -> None:
        nonlocal resets, early_closes
        version = 0
        milestone = None
        headers = fleet.auth(fleet.customer) | {"Last-Event-ID": "0"}
        async with observers.stream(
            "GET", f"/api/orders/{order}/track", headers=headers
        ) as response:
            async for item in frames(response):
                if item.name == "reset":
                    resets += 1
                    return
                if item.name == "milestone":
                    version += 1
                    assert item.version == str(version) and item.data["version"] == version
                    milestone = item.data["kind"]
                else:
                    assert item.name in ("snapshot", "update")
                    assert item.data["order_id"] == str(order) and item.data["version"] == version
                    if item.data["status"] == "DELIVERED":
                        assert milestone == "DELIVERED"
                        terminals.add(order)
        if order not in terminals:
            early_closes += 1

    admin_samples = 0
    admin_failures: list[int] = []

    async def admin_health() -> None:
        nonlocal admin_samples
        assert admin_headers is not None
        while not stop.is_set():
            response = await observers.get(
                "/api/admin/dispatch-health?scope=evaluation", headers=admin_headers
            )
            if response.status_code == 200:
                data = response.json()
                assert data["scope"] == "evaluation"
                assert data["enabled_riders"] == 100 and data["total_slots"] == 200
                assert data["online_riders"] + data["offline_riders"] == 100
                assert data["occupied_slots"] == data["pending_offers"] + data["assigned_offers"]
                assert 0 <= data["available_online_slots"] <= data["online_slots"] <= 200
                assert data["due_jobs"] <= data["queued_jobs"]
                admin_samples += 1
            else:
                admin_failures.append(response.status_code)
            try:
                await asyncio.wait_for(stop.wait(), 10)
            except TimeoutError:
                pass

    async def flood(order: UUID) -> None:
        async def ask() -> int:
            response = await observers.post(
                "/api/support/ask",
                headers=fleet.auth(fleet.customer),
                json={"order_id": str(order), "question": "Where is my order?"},
            )
            if response.status_code not in (200, 429):
                error = (
                    response.json().get("error", {}).get("code")
                    if response.headers.get("Content-Type", "").startswith("application/json")
                    else None
                )
                raise AssertionError(
                    f"Support burst returned HTTP {response.status_code} "
                    f"(error={error}, elapsed={time.monotonic() - started:.1f}s)"
                )
            if response.status_code == 429:
                assert int(response.headers["Retry-After"]) > 0
                assert response.json()["error"]["code"] == "TOO_MANY_REQUESTS"
            return response.status_code

        codes = await asyncio.gather(*(ask() for _ in range(20)))
        print(f"Support burst: 200={codes.count(200)} 429={codes.count(429)}", flush=True)
        if all_features:
            assert 429 in codes, "Support rate limit was not exercised"

    async def place(team: Fleet, i: int) -> UUID:
        if not mixed:
            return await team.create_order()
        metres = (2000, 2400, 2100, -2000, -2400, 2200)[i % 6]
        return await team.create_order(lat=18.52 + metres / 111195, lng=73.86)

    async def orders(i: int) -> None:
        if burst:
            async with preparation:
                order = await place(fleet, i)
                submitted.add(order)
                if i % 10 == 0:
                    group.create_task(observe(order))
                await fleet.pay_and_prepare(order)
        else:
            # Issue new customer requests on schedule even when the kitchen backs up.
            await asyncio.sleep(max(0, started + i * 0.4 - time.monotonic()))
            order = await place(customer, i)
            if i % 10 == 0:
                group.create_task(observe(order))
            submitted.add(order)
            if support_burst and i % 50 == 25:
                group.create_task(flood(order))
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

    missed_batches = 0

    async def gps() -> None:
        nonlocal missed_batches
        sequence = 0
        longest = 0.0
        worst_lag = 0.0
        while not stop.is_set():
            scheduled = started + sequence * 5
            submitted_at = time.monotonic()
            worst_lag = max(worst_lag, submitted_at - scheduled)
            results = await ping_batch(step=sequence, sequence=sequence + 2)
            failed = [response.status_code for response in results if response.status_code != 200]
            assert not failed, f"GPS batch {sequence} failed with {failed}"
            ended = time.monotonic()
            longest = max(longest, ended - submitted_at)
            if ended >= scheduled + 5:
                missed_batches += 1
            sequence += 1
            try:
                await asyncio.wait_for(
                    stop.wait(), max(0.01, started + sequence * 5 - time.monotonic())
                )
            except TimeoutError:
                pass
        print(f"{sequence * 100} GPS writes", flush=True)
        print(
            f"GPS longest batch {longest:.3f}s, worst launch lag {worst_lag:.3f}s, "
            f"missed deadlines {missed_batches}",
            flush=True,
        )

    async def poll(rider: UUID) -> None:
        path = f"/api/riders/{rider}/offers"
        headers = fleet.auth(rider)
        requested = time.time()
        response = await fleet.client.get(path, headers=headers)
        assert response.status_code == 200
        received = time.time()
        for item in response.json()["offers"]:
            order = UUID(item["order_id"])
            first_seen.setdefault(order, received)
            first_request.setdefault(order, requested)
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

        if mixed:
            await inspect_pair(rider)

    async def inspect_pair(rider: UUID) -> None:
        nonlocal candidates
        active = {o for o, owner in accepted.items() if owner == rider and o not in delivered}
        if len(active) != 2:
            return
        candidates += 1
        response = await fleet.client.get(f"/api/riders/{rider}/route", headers=fleet.auth(rider))
        if not check_routes:
            assert response.status_code == 404
            return
        assert response.status_code == 200
        plan = response.json()
        if not plan["stops"]:
            return
        first, second = plan["stops"]
        if all_features:
            assert all("delivery" not in stop for stop in plan["stops"])
        pair = UUID(first["order_id"]), UUID(second["order_id"])
        assert set(pair) == active and plan["pickup"]
        if pair in formed:
            return
        formed.add(pair)
        assert first["added_minutes"] == 0 and 1 <= second["added_minutes"] <= 3
        assert plan["saved_metres"] >= (plan["saved_metres"] + plan["outbound_metres"]) * 0.1
        savings.append(plan["saved_metres"])
        extras.extend([first["added_minutes"], second["added_minutes"]])

    async def finish(order: UUID) -> None:
        result = await fleet.move(order, accepted[order], "PICKED_UP")
        assert result.status_code == 200, f"PICKED_UP HTTP {result.status_code}"
        if all_features:
            rider = accepted[order]
            pin = await fleet.client.get(
                f"/api/riders/{rider}/assignments/{order}/pin", headers=fleet.auth(rider)
            )
            assert pin.status_code == 200, f"Private pin HTTP {pin.status_code}"
            assert set(pin.json()) == {"lat", "lng"}
            assert pin.headers["cache-control"] == "private, no-store"
        extra: dict[str, str] = {}
        if handoff:
            response = await fleet.client.get(
                f"/api/orders/{order}/handoff", headers=fleet.auth(fleet.customer)
            )
            assert response.status_code == 200, f"Handoff HTTP {response.status_code}"
            assert response.headers["cache-control"] == "private, no-store"
            code: str = response.json()["code"]
            assert len(code) == 10 and all(c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567" for c in code)
            extra["handoff_code"] = code
        result = await fleet.move(order, accepted[order], "DELIVERED", **extra)
        assert result.status_code == 200, f"DELIVERED HTTP {result.status_code}"
        delivered.add(order)

    async def deliveries() -> None:
        while len(delivered) < count:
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
                if len(ready) < count or len(accepted) < 200:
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
                await audit_reservations(fleet, completed=0, live=200)
                print("200 occupied slots, 100 waiting. Releasing 20.", flush=True)
                batch = batch[:20]
            elif burst and len(delivered) == 20 and len(accepted) < 220:
                await asyncio.sleep(0.5)
                continue
            await asyncio.gather(*(finish(order) for order in batch))
            if len(delivered) < count:
                await asyncio.sleep(0.5)
        stop.set()

    async with (
        AsyncClient(
            base_url=fleet.client.base_url,
            limits=Limits(max_connections=6),
            trust_env=False,
            timeout=30,
        ) as buyer,
        AsyncClient(base_url=fleet.client.base_url, trust_env=False, timeout=30) as observers,
        asyncio.timeout(480),
        asyncio.TaskGroup() as group,
    ):
        customer = replace(fleet, client=buyer)
        group.create_task(gps())
        group.create_task(deliveries())
        if admin_headers is not None:
            group.create_task(admin_health())
        for i in range(count):
            group.create_task(orders(i))
    assert submitted == ready == delivered == accepted.keys()
    print(f"Drained in {time.monotonic() - started:.1f}s", flush=True)
    print(f"SSE delivered={len(terminals)}, resets={resets}, early closes={early_closes}")
    if mixed:
        print(
            f"Two assignments={candidates}, formed={len(formed)}, saved={sum(savings):.1f}m, "
            f"added minutes/customer mean={sum(extras) / max(1, len(extras)):.3f}, "
            f"max={max(extras, default=0):.3f}"
        )
        if check_routes:
            assert formed, "Route feature was never exercised"
    # Wall clocks must be synchronized. Keep observer SQL off the HTTP request path.
    assert first_seen.keys() == delivered
    async with fleet.db.connect() as conn:
        observed = (
            await conn.execute(
                text("""
            SELECT percentile_cont(.95) WITHIN GROUP (ORDER BY seen - extract(epoch FROM ready_at))
              AS rider,
              percentile_cont(.95) WITHIN GROUP (ORDER BY seen - extract(epoch FROM first))
              AS visibility,
              percentile_cont(.95) WITHIN GROUP (ORDER BY seen - requested) AS inbox_http,
              percentile_cont(.95) WITHIN GROUP (ORDER BY requested - extract(epoch FROM first))
              AS wait_poll,
              percentile_cont(.99) WITHIN GROUP (ORDER BY seen - extract(epoch FROM ready_at))
              AS rider_p99,
              max(seen - extract(epoch FROM ready_at)) AS rider_max,
              count(*) FILTER (WHERE seen - extract(epoch FROM ready_at) >= 2) AS rider_late
            FROM unnest(CAST(:ids AS uuid[]), CAST(:times AS float8[]),
                        CAST(:requests AS float8[])) q(id,seen,requested)
            JOIN orders o ON o.id=q.id
            JOIN (SELECT order_id,min(offered_at) AS first FROM offers GROUP BY order_id) x
              ON x.order_id=o.id
        """),
                {
                    "ids": list(first_seen),
                    "times": list(first_seen.values()),
                    "requests": [first_request[order] for order in first_seen],
                },
            )
        ).one()
    print(
        f"Rider HTTP receipt p95 from READY {observed.rider:.3f}s, "
        f"from first offer {observed.visibility:.3f}s"
    )
    print(
        f"Rider receipt p99={observed.rider_p99:.3f}s, max={observed.rider_max:.3f}s, "
        f"at or above 2s={observed.rider_late}. "
        f"First offer to poll start p95={observed.wait_poll:.3f}s, "
        f"inbox HTTP request p95={observed.inbox_http:.3f}s"
    )
    if handoff:
        print(f"Private delivery confirmations completed={len(delivered)}")
    if all_features:
        print(f"Private pin reads after pickup={len(delivered)}")
    if admin_headers is not None:
        print(f"Admin snapshots successful={admin_samples}, HTTP failures={admin_failures}")
    await audit(fleet, burst=burst, orders=count)
    if admin_headers is not None:
        assert admin_samples > 0 and not admin_failures, "Admin snapshot errors under load"
    assert len(terminals) == count // 10 and resets == early_closes == 0
    if not burst:
        assert observed.rider < 2, "Rider HTTP receipt p95 reached the 2 second limit"
        assert missed_batches == 0, "GPS writes did not keep up with the five-second cadence"


async def main(
    url: str, burst: bool, support_burst: bool, mixed: bool, slow_fleet: bool, count: int
) -> None:
    settings = Settings()
    if not settings.enable_eval or not settings.webhook_secret:
        raise RuntimeError("Set ENABLE_EVAL=true and WEBHOOK_SECRET on the disposable stack")
    if settings.enable_judging and not settings.eval_webhook_secret:
        raise RuntimeError("Set a disposable EVAL_WEBHOOK_SECRET for judging")
    print(f"Orders={count}, riders=100, judging={settings.enable_judging}", flush=True)
    admin_id = os.environ.get("LOAD_TEST_ADMIN_ID")
    admin_headers: dict[str, str] | None = None
    if admin_id is not None:
        assert settings.jwt_secret is not None
        admin_token = issue_token(Actor(id=UUID(admin_id), role=Role.ADMIN), settings.jwt_secret)
        admin_headers = {"Authorization": f"Bearer {admin_token}"}
    db = create_engine(settings)
    try:
        async with db.connect() as conn:
            if admin_id is None:
                if settings.enable_judging and settings.enable_demo_store:
                    dirty = await conn.scalar(
                        text(
                            "SELECT EXISTS(SELECT 1 FROM actors WHERE NOT is_demo) "
                            "OR EXISTS(SELECT 1 FROM orders)"
                        )
                    )
                else:
                    dirty = await conn.scalar(text("SELECT EXISTS(SELECT 1 FROM actors)"))
            else:
                dirty = await conn.scalar(
                    text("SELECT EXISTS(SELECT 1 FROM actors WHERE id<>:admin)"),
                    {"admin": UUID(admin_id)},
                )
            if dirty:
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
                signing_env="EVAL_WEBHOOK_SECRET" if settings.enable_judging else "WEBHOOK_SECRET",
            )
            assert len(fleet.riders) == 100
            await simulate(
                fleet,
                burst,
                support_burst,
                mixed,
                slow_fleet,
                settings.enable_handoff_code and not settings.enable_judging,
                admin_headers,
                count,
            )
    finally:
        await db.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8080")
    parser.add_argument(
        "--mixed", action="store_true", help="Vary drops and inspect two-order routes"
    )
    parser.add_argument(
        "--slow-fleet", action="store_true", help="Move half the riders at quarter speed"
    )
    profile = parser.add_mutually_exclusive_group()
    profile.add_argument(
        "--support-burst",
        action="store_true",
        help="Ask 20 questions every 20 seconds during paced delivery",
    )
    profile.add_argument("--burst", action="store_true", help="Hold 200 slots and queue 100 orders")
    parser.add_argument("--orders", type=int, choices=(200, 300), default=300)
    args = parser.parse_args()
    if args.burst and args.orders != 300:
        parser.error("--burst requires 300 orders to saturate 200 slots and queue 100 orders")
    asyncio.run(
        main(args.url, args.burst, args.support_burst, args.mixed, args.slow_fleet, args.orders)
    )
