from collections.abc import AsyncIterator

import pytest
from httpx import ASGITransport, AsyncClient

from tomato.api import create_app


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
async def client(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[AsyncClient]:
    if "integration" not in request.keywords:
        monkeypatch.setenv("POSTGRES_PASSWORD", "unused")
    app = create_app()
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
            yield http
