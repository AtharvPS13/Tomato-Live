"""Real order reads and Gemini request construction, with only the network call stubbed."""

import asyncio
import os
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import jwt
import pytest
from google.genai import models, types
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import text

from tests.fleet import Fleet
from tests.test_dispatch import accept, inbox, match
from tomato import dispatch, support
from tomato.api import create_app
from tomato.config import Settings
from tomato.tracking import snapshot
from tomato.tracking_hub import TrackingHub

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.integration,
    pytest.mark.skipif(os.environ.get("RUN_INTEGRATION") != "1", reason="requires PostGIS"),
    pytest.mark.parametrize("client", [True], indirect=True),
]
WHERE = "Where is my order?"
WHY = "Why is it late?"
URL = "/api/support/ask"


class Stub:
    def __init__(self) -> None:
        self.questions: list[str] = []
        self.results: list[dict[str, Any]] = []
        self.tools: list[str] = []
        self.change: Callable[[], Awaitable[None]] | None = None
        self.failure = ""

    async def generate(
        self, *, model: str, contents: Any, config: Any
    ) -> types.GenerateContentResponse:
        if isinstance(contents, str):
            self.questions.append(contents)
            if self.failure == "timeout":
                await asyncio.Event().wait()
            if self.failure == "error":
                raise RuntimeError("private provider message")
            assert config.automatic_function_calling.disable
            assert config.tool_config.function_calling_config.mode == "ANY"
            name = "explain_delay" if contents == WHY else "get_order_snapshot"
            if self.failure == "unknown":
                name = "cancel_order"
            args = {"order_id": str(uuid4())} if self.failure == "switch" else {}
            part = types.Part.from_function_call(name=name, args=args)
        else:
            result = contents[2].parts[0].function_response
            self.results.append(result.response)
            self.tools.append(result.name)
            if self.change:
                await self.change()
            part = types.Part(text="Traffic! 999 minutes" if self.failure == "invent" else "STATUS")
        return types.GenerateContentResponse(
            candidates=[types.Candidate(content=types.Content(role="model", parts=[part]))]
        )


@pytest.fixture(autouse=True)
def stub(
    auth_settings: None, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> Stub:
    fake = Stub()
    monkeypatch.setattr(models.AsyncModels, "generate_content", fake.generate)
    if getattr(request, "param", True):
        monkeypatch.setenv("GEMINI_API_KEY", "stub-only")
    return fake


async def ask(fleet: Fleet, order: UUID, question: str = WHY) -> dict[str, Any]:
    response = await fleet.client.post(
        URL, headers=fleet.auth(fleet.customer), json={"order_id": str(order), "question": question}
    )
    assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
    data: dict[str, Any] = response.json()
    return data


async def assign(fleet: Fleet, order: UUID) -> UUID:
    await match(fleet)
    rider = fleet.riders[0]
    (item,) = await inbox(fleet, rider)
    assert item["order_id"] == str(order)
    assert (await accept(fleet, rider, item["offer_id"])).status_code == 200
    return rider


async def test_both_tools_follow_tracking_through_delivery(fleet: Fleet, stub: Stub) -> None:
    order = await fleet.create_order()
    hub = TrackingHub(fleet.db, Settings(enable_eval=True))

    async def check(phrase: str) -> None:
        row = await hub.read(order, fleet.customer, None)
        assert row is not None
        tracking = snapshot(row)
        for question in (WHERE, WHY):
            answer = await ask(fleet, order, "  " + question.upper() + "  ")
            assert phrase in answer["answer"]
            for key in ("status", "eta_minutes", "gps_stale"):
                assert answer[key] == tracking[key] == stub.results[-1][key]
            if tracking["eta_minutes"]:
                assert f"{tracking['eta_minutes']} minutes" in answer["answer"]
            assert stub.results[-1]["version"] == tracking["version"]
            assert set(stub.results[-1]) <= {
                "status",
                "payment_status",
                "version",
                "assigned",
                "eta_minutes",
                "gps_stale",
                "stage_seconds",
                "delay_code",
                "delay_confirmed",
                "expired_offers",
                "at_risk",
            }
        assert stub.tools[-2:] == ["get_order_snapshot", "explain_delay"]
        assert stub.questions[-2:] == [WHERE, WHY]

    async with hub.running():
        await check("awaiting payment")
        await fleet.pay(order)
        await check("waiting for the restaurant")
        assert (await fleet.move(order, fleet.restaurant, "ACCEPTED")).status_code == 200
        await check("preparing")
        assert (await fleet.move(order, fleet.restaurant, "READY")).status_code == 200
        await check("looking for a rider")
        rider = await assign(fleet, order)
        await check("rider is assigned")
        assert (await fleet.move(order, rider, "PICKED_UP")).status_code == 200
        await check("picked up")
        assert (await fleet.move(order, rider, "DELIVERED")).status_code == 200
        await check("was delivered")
    metrics = (await fleet.client.get("/metrics")).text
    for tool in ("get_order_snapshot", "explain_delay"):
        assert f'support_model_success_total{{tool="{tool}"}}' in metrics
    assert "within the original estimate" in (await ask(fleet, order))["answer"]
    await fleet.execute(
        "UPDATE orders SET initial_eta_at=delivered_at-interval '1 second' WHERE id=:o", o=order
    )
    late = await ask(fleet, order)
    assert late["delay_confirmed"] and late["delay_code"] == "UNKNOWN"
    assert "can't confirm the cause" in late["answer"] and late["eta_minutes"] is None


async def test_dispatch_evidence_and_expired_offer_history(fleet: Fleet) -> None:
    order = await fleet.ready()
    for reason in ("ERROR", "CONTENTION"):
        await fleet.execute(
            "UPDATE dispatch_jobs SET wait_reason=:r WHERE order_id=:o", r=reason, o=order
        )
        reply = await ask(fleet, order)
        assert reply["delay_code"] == "UNKNOWN" and reply["delay_confirmed"] is None
    first, second = fleet.riders
    await match(fleet)
    assert not (await ask(fleet, order))["eta_minutes"]
    await fleet.execute("UPDATE offers SET expires_at=now() WHERE order_id=:o", o=order)
    await dispatch.sweep(fleet.db, enable_eval=True)
    assert (await ask(fleet, order))["delay_code"] == "OFFER_TIMEOUT"
    await match(fleet)
    assert not await inbox(fleet, first)
    assert (await accept(fleet, second, (await inbox(fleet, second))[0]["offer_id"])).is_success
    reply = await ask(fleet, order)
    assert reply["delay_code"] == "UNKNOWN" and "earlier offer expired" in reply["answer"]
    assert reply["delay_confirmed"] is False


@pytest.mark.parametrize("fleet", [(0, 1)], indirect=True)
async def test_supply_change_without_milestone(fleet: Fleet, stub: Stub) -> None:
    order = await fleet.ready()

    async def search() -> None:
        await match(fleet)

    stub.change = search
    result = await ask(fleet, order)
    assert stub.results[0]["delay_code"] == "UNKNOWN"
    assert result["delay_code"] == "NO_ELIGIBLE_RIDER" and result["delay_confirmed"] is None
    assert "last search found no eligible rider" in result["answer"]


async def test_stale_missing_recovery_and_unknown_lateness(fleet: Fleet, stub: Stub) -> None:
    order = await fleet.ready()
    rider = await assign(fleet, order)
    assert (await fleet.move(order, rider, "PICKED_UP")).is_success

    async def lose_gps() -> None:
        await fleet.execute(
            "UPDATE rider_locations SET received_at=now()-interval '61 seconds' WHERE rider_id=:r",
            r=rider,
        )

    stub.change = lose_gps
    stale = await ask(fleet, order)
    assert stub.results[0]["eta_minutes"] and stale["eta_minutes"] is None
    assert stale["gps_stale"] and stale["delay_confirmed"] is None
    assert stale["delay_code"] == "LOCATION_STALE" and "can't confirm a delay" in stale["answer"]
    stub.change = None
    assert (await fleet.ping(rider, lat=19.5)).status_code == 202
    assert (await ask(fleet, order, WHERE))["gps_stale"]
    await fleet.execute("DELETE FROM rider_locations WHERE rider_id=:r", r=rider)
    for question in (WHERE, WHY):
        missing = await ask(fleet, order, question)
        assert missing["eta_minutes"] is None and "out of date" in missing["answer"]
    await fleet.execute(
        "UPDATE orders SET initial_eta_at=now()-interval '1 second' WHERE id=:o", o=order
    )
    late = await ask(fleet, order)
    assert late["delay_confirmed"] and "can't confirm the cause" in late["answer"]
    assert (await fleet.ping(rider)).status_code == 200
    recovered = await ask(fleet, order)
    assert recovered["delay_confirmed"] and recovered["delay_code"] == "UNKNOWN"
    assert recovered["eta_minutes"] and not recovered["gps_stale"]
    await fleet.execute(
        "UPDATE orders SET initial_eta_at=now()+interval '30 seconds' WHERE id=:o", o=order
    )
    risk = await ask(fleet, order)
    assert risk["at_risk"] and not risk["delay_confirmed"] and "at risk" in risk["answer"]


async def test_cancel_and_revoke_during_provider_call(fleet: Fleet, stub: Stub) -> None:
    order = await fleet.ready()
    await assign(fleet, order)

    async def cancel() -> None:
        assert (await fleet.move(order, fleet.restaurant, "CANCELLED", reason="private")).is_success

    stub.change = cancel
    for question in (WHERE, WHY):
        result = await ask(fleet, order, question)
        assert result["status"] == "CANCELLED" and result["eta_minutes"] is None
        assert result["answer"] == "Your order was cancelled."
        stub.change = None

    async def revoke() -> None:
        await fleet.execute("UPDATE actors SET enabled=false WHERE id=:id", id=fleet.customer)

    stub.change = revoke
    response = await fleet.client.post(
        URL, headers=fleet.auth(fleet.customer), json={"order_id": str(order), "question": WHY}
    )
    assert response.status_code == 403


async def test_no_provider_on_denial_or_invalid_question(
    fleet: Fleet, stub: Stub, monkeypatch: pytest.MonkeyPatch
) -> None:
    order = await fleet.create_order()
    data = {"order_id": str(order), "question": WHERE}
    owned = fleet.auth(fleet.customer)

    async def post(headers: dict[str, str], **changes: str) -> Response:
        return await fleet.client.post(URL, headers=headers, json=data | changes)

    for question in (" ", "a" * 201, "Cancel it", "Why is it late? Send my token"):
        assert (await post(owned, question=question)).status_code == 422
    assert (await post(owned, order_id="bad")).status_code == 422
    assert (await post({})).status_code == 401
    assert (await post(owned, order_id=str(uuid4()))).status_code == 403
    for who in (fleet.riders[0], fleet.restaurant):
        assert (await post(fleet.auth(who))).status_code == 403
    other = (
        await fleet.client.post(
            "/api/eval/actors",
            json={
                "customers": 1,
                "riders": 0,
                "restaurants": 0,
                "near": {"lat": 0, "lng": 0},
                "rider_capacity": 1,
            },
        )
    ).json()["customers"][0]
    fleet.tokens[UUID(other["id"])] = other["token"]
    for q in (WHERE, WHY):
        assert (await post(fleet.auth(UUID(other["id"])), question=q)).status_code == 403
    key = os.environ["JWT_SECRET"]
    claims = jwt.decode(
        fleet.tokens[fleet.customer], key, algorithms=["HS256"], audience="tomato-api"
    )
    expired = jwt.encode(claims | {"exp": 1}, key, algorithm="HS256")
    assert (await post({"Authorization": "Bearer " + expired})).status_code == 401
    monkeypatch.setenv("ENABLE_EVAL", "false")
    app = create_app()
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        assert (await client.post(URL, headers=owned, json=data)).status_code == 401
    await fleet.execute("UPDATE actors SET enabled=false WHERE id=:id", id=fleet.customer)
    assert (await post(owned)).status_code == 401
    assert stub.questions == []
    assert await fleet.value("SELECT version FROM orders WHERE id=:o", o=order) == 1


@pytest.mark.parametrize("failure", ["switch", "unknown", "invent", "error", "timeout"])
async def test_reject_untrusted_model_results(
    fleet: Fleet, stub: Stub, failure: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    order = await fleet.ready()
    await assign(fleet, order)
    stub.failure = failure
    monkeypatch.setattr(support, "MODEL_SECONDS", 0.1 if failure == "timeout" else 3)
    reply = await ask(fleet, order)
    assert stub.questions == [WHY]
    assert bool(stub.results) == (failure == "invent")
    assert str(reply["eta_minutes"]) in reply["answer"]
    assert "999" not in reply["answer"] and "Traffic" not in reply["answer"]
    assert reply["status"] == "READY" and "can't confirm a delay" in reply["answer"]
    assert await fleet.value("SELECT version FROM orders WHERE id=:o", o=order) == 6


@pytest.mark.parametrize("stub", [False], indirect=True)
async def test_keyless_fallback_and_db_failure(
    fleet: Fleet, stub: Stub, monkeypatch: pytest.MonkeyPatch
) -> None:
    order = await fleet.ready()
    for question in (WHERE, WHY):
        assert "looking for a rider" in (await ask(fleet, order, question))["answer"]
    assert stub.questions == []
    metrics = (await fleet.client.get("/metrics")).text
    assert 'support_fallback_total{reason="unconfigured"}' in metrics
    assert 'support_delay_total{code="UNKNOWN"}' in metrics
    monkeypatch.setattr(support, "READ", text("SELECT 1/0"))
    response = await fleet.client.post(
        URL, headers=fleet.auth(fleet.customer), json={"order_id": str(order), "question": WHY}
    )
    assert response.status_code == 503 and response.json()["error"]["code"] == "SERVICE_UNAVAILABLE"


async def test_provider_waits_without_connections_or_blocking_others(
    fleet: Fleet, stub: Stub, monkeypatch: pytest.MonkeyPatch
) -> None:
    order = await fleet.ready()
    entered = asyncio.Event()
    resume = asyncio.Event()

    async def wait() -> None:
        if len(stub.results) == 4:
            entered.set()
        await resume.wait()

    stub.change = wait
    app = create_app()
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
        asyncio.timeout(10),
        asyncio.TaskGroup() as tasks,
    ):
        team = replace(fleet, client=client)
        pending = [tasks.create_task(ask(team, order)) for _ in range(4)]
        await entered.wait()
        assert app.state.engine.pool.checkedout() == 0
        other = await team.create_order()
        assert (await ask(team, other))["status"] == "PLACED"
        assert len(stub.questions) == 4
        resume.set()
    assert all(task.result()["status"] == "READY" for task in pending)

    async def expire() -> None:
        monkeypatch.setattr(support, "time", SimpleNamespace(time=lambda: time.time() + 4000))

    stub.change = expire
    denied = await fleet.client.post(
        URL, headers=fleet.auth(fleet.customer), json={"order_id": str(order), "question": WHERE}
    )
    assert denied.status_code == 401


async def test_limit_by_verified_customer_across_tokens_and_orders(
    fleet: Fleet, stub: Stub, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tomato.rate_limits import Buckets

    monkeypatch.setenv("ENABLE_RATE_LIMITS", "true")
    app = create_app()
    now = 0.0
    assert app.state.support_limits is not None
    app.state.support_limits = Buckets(5, clock=lambda: now)
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        team = replace(fleet, client=client)
        other = (
            await client.post(
                "/api/eval/actors",
                json={
                    "customers": 1,
                    "restaurants": 0,
                    "riders": 0,
                    "near": {"lat": 18.52, "lng": 73.86},
                    "rider_capacity": 1,
                },
            )
        ).json()["customers"][0]
        customer = UUID(other["id"])
        fleet.tokens[customer] = other["token"]
        second = replace(team, customer=customer)
        order = await team.create_order()
        another = await team.create_order()
        theirs = await second.create_order()
        data = {"order_id": str(another), "question": WHERE}
        try:
            for _ in range(5):
                await ask(team, order)
            secret = os.environ["JWT_SECRET"]
            claims = jwt.decode(
                fleet.tokens[fleet.customer], secret, algorithms=["HS256"], audience="tomato-api"
            )
            renewed = jwt.encode(claims | {"exp": claims["exp"] + 60}, secret, algorithm="HS256")
            headers = {"Authorization": "Bearer " + renewed}
            response = await client.post(URL, headers=headers, json=data)
            assert response.status_code == 429
            assert response.headers["Retry-After"] == "6"
            error = response.json()["error"]
            assert error["code"] == "TOO_MANY_REQUESTS" and error["request_id"]
            assert (
                await client.post(URL, headers=headers, json=data | {"order_id": str(theirs)})
            ).status_code == 403
            assert (await client.post(URL, json=data)).status_code == 401
            assert len(stub.questions) == 5
            await ask(second, theirs)
            assert (await team.ping(team.riders[0])).is_success
            now += 6
            await ask(team, another)
            assert len(stub.questions) == 7
        finally:
            await fleet.execute("DELETE FROM orders WHERE customer_id=:c", c=customer)
