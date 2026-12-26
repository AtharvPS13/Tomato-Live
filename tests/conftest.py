import secrets
from collections.abc import AsyncIterator
from uuid import UUID

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from tests.fleet import Fleet
from tomato.api import create_app
from tomato.config import Settings
from tomato.db import create_engine


@pytest.fixture(autouse=True)
def auth_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JWT_SECRET", secrets.token_hex(32))
    monkeypatch.setenv("WEBHOOK_SECRET", secrets.token_hex(32))
    monkeypatch.setenv("ENABLE_EVAL", "false")
    monkeypatch.setenv("ENABLE_JUDGING", "false")
    monkeypatch.setenv("EVAL_WEBHOOK_SECRET", "")
    monkeypatch.setenv("ENABLE_DEMO_STORE", "false")
    monkeypatch.setenv("ENABLE_RATE_LIMITS", "false")
    monkeypatch.setenv("ENABLE_HANDOFF_CODE", "false")
    monkeypatch.setenv("ENABLE_ROUTE_BATCHING", "false")
    monkeypatch.setenv("ENABLE_FLEET_TRAFFIC", "false")
    monkeypatch.setenv("GEMINI_API_KEY", "")


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
async def client(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[AsyncClient]:
    if "integration" not in request.keywords:
        monkeypatch.setenv("POSTGRES_PASSWORD", "unused")
    if getattr(request, "param", False):
        monkeypatch.setenv("ENABLE_EVAL", "true")
    app = create_app()
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
            yield http


@pytest.fixture
async def fleet(client: AsyncClient, request: pytest.FixtureRequest) -> AsyncIterator[Fleet]:
    count, capacity = getattr(request, "param", (2, 1))
    response = await client.post(
        "/api/eval/actors",
        json={
            "customers": 1,
            "restaurants": 1,
            "riders": count,
            "rider_capacity": capacity,
            "near": {"lat": 18.52, "lng": 73.86},
        },
    )
    assert response.status_code == 200
    batch = response.json()
    tokens = {UUID(a["id"]): a["token"] for group in batch.values() for a in group}
    db = create_engine(Settings())
    team = Fleet(
        client,
        db,
        UUID(batch["customers"][0]["id"]),
        UUID(batch["restaurants"][0]["id"]),
        sorted(UUID(r["id"]) for r in batch["riders"]),
        tokens,
    )
    try:
        yield team
    finally:
        async with db.begin() as conn:
            await conn.execute(
                text("DELETE FROM orders WHERE customer_id=ANY(:ids)"), {"ids": list(tokens)}
            )
            await conn.execute(text("DELETE FROM actors WHERE id=ANY(:ids)"), {"ids": list(tokens)})
        await db.dispose()
