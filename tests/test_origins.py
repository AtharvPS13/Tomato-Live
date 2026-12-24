import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from tomato.api import create_app
from tomato.config import Settings


@pytest.mark.parametrize(
    "value",
    [
        "*",
        "https://*.workers.dev",
        "http://remote.example",
        "https://host/",
        "https://user@host",
        "https://host/?query",
        "null",
        "https://web:99999",
        "https://x,",
    ],
)
def test_reject_unsafe_origins(value: str) -> None:
    with pytest.raises(ValidationError):
        Settings(postgres_password="unused", web_origins=value)


@pytest.mark.anyio
async def test_browser_contract_and_unhandled_error(monkeypatch: pytest.MonkeyPatch) -> None:
    origin = "https://demo.example"
    monkeypatch.setenv("WEB_ORIGINS", origin + ", http://localhost:5173")
    monkeypatch.setenv("POSTGRES_PASSWORD", "unused")
    app = create_app()

    @app.get("/broken")
    async def broken() -> None:
        raise RuntimeError

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://api") as client:
        headers = {
            "Origin": origin,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": (
                "Authorization, Content-Type, Idempotency-Key, Last-Event-ID, Accept"
            ),
        }
        preflight = await client.options("/api/orders", headers=headers)
        assert preflight.status_code == 200
        assert preflight.headers["Access-Control-Allow-Origin"] == origin
        headers["Access-Control-Request-Headers"] = "X-Signature"
        assert (await client.options("/api/payments/webhook", headers=headers)).status_code == 400
        for path, status in (("/api/auth/me", 401), ("/broken", 500), ("/missing", 404)):
            result = await client.get(path, headers={"Origin": origin})
            assert result.status_code == status
            assert result.headers["Access-Control-Allow-Origin"] == origin
            assert result.headers["Access-Control-Expose-Headers"] == "Retry-After, Date"
            assert "Access-Control-Allow-Credentials" not in result.headers
        for foreign in ({}, {"Origin": origin + ".invalid"}):
            result = await client.get("/health/live", headers=foreign)
            assert result.status_code == 200 and "Access-Control-Allow-Origin" not in result.headers
