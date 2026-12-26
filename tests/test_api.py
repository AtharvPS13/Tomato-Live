from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from httpx import AsyncClient
from pydantic import ValidationError

from tomato import api
from tomato.config import Settings


def test_missing_password(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("POSTGRES_PASSWORD", raising=False)
    with pytest.raises(ValidationError, match="postgres_password"):
        Settings()


def test_password_is_escaped_and_redacted(monkeypatch: pytest.MonkeyPatch) -> None:
    password = "dev/@#?+%"
    monkeypatch.setenv("POSTGRES_PASSWORD", password)
    settings = Settings()
    assert settings.database_url.password == password
    assert password not in repr(settings)
    assert password not in str(settings.database_url)


@pytest.mark.anyio
async def test_live_when_database_is_down(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(api, "check_database", AsyncMock(side_effect=TimeoutError("private")))
    assert (await client.get("/health/live")).json() == {"status": "ok"}
    failure = await client.get("/health/ready")
    assert failure.status_code == 503
    assert "private" not in failure.text


@pytest.mark.anyio
async def test_docs_and_metrics(client: AsyncClient) -> None:
    index = await client.get("/")
    assert index.status_code == 200
    assert 'href="/docs"' in index.text and 'href="/health/ready"' in index.text
    assert (await client.get("/docs")).status_code == 200
    schema = (await client.get("/openapi.json")).json()
    assert schema["info"]["title"] == "Tomato Live"
    assert "/health/ready" in schema["paths"]
    stream = schema["paths"]["/api/orders/{order_id}/track"]["get"]
    assert "text/event-stream" in stream["responses"]["200"]["content"]
    location = schema["paths"]["/api/riders/{rider_id}/location"]["post"]
    assert "202" in location["responses"]
    support = schema["paths"]["/api/support/ask"]["post"]
    assert support["security"] == [{"HTTPBearer": []}]
    assert {"200", "401", "403", "422", "503"} <= support["responses"].keys()
    schemas = schema["components"]["schemas"]
    assert schemas["Question"]["properties"]["order_id"]["format"] == "uuid"
    question = schemas["Question"]["properties"]["question"]
    assert question["maxLength"] == 200
    assert question["examples"] == ["Where is my order?", "Why is it late?"]
    assert {"answer", "status", "eta_minutes", "gps_stale", "delay_code", "delay_confirmed"} <= (
        schemas["Answer"]["properties"].keys()
    )
    assert "/metrics" not in schema["paths"]
    assert "python_info" in (await client.get("/metrics")).text


def test_judging_requires_opt_in_and_separate_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("POSTGRES_PASSWORD", "unused")
    monkeypatch.setenv("ENABLE_JUDGING", "true")
    with pytest.raises(ValueError, match="ENABLE_EVAL"):
        api.create_app()
    monkeypatch.setenv("ENABLE_EVAL", "true")
    settings = Settings()
    assert settings.webhook_secret and settings.jwt_secret
    for value in (
        "",
        " ",
        settings.webhook_secret.get_secret_value(),
        settings.jwt_secret.get_secret_value(),
    ):
        monkeypatch.setenv("EVAL_WEBHOOK_SECRET", value)
        with pytest.raises(ValueError, match="EVAL_WEBHOOK_SECRET"):
            api.create_app()
    monkeypatch.setenv("ENABLE_DEMO_STORE", "true")
    monkeypatch.setenv("ENABLE_JUDGING", "false")
    with pytest.raises(ValueError, match="ENABLE_JUDGING"):
        api.create_app()
