import os
import secrets
from time import time
from uuid import uuid4

import jwt
import pytest
from httpx import AsyncClient, Response

from tomato.api import create_app
from tomato.auth import AUDIENCE, ISSUER

pytestmark = pytest.mark.anyio


def assert_error(response: Response, status: int, code: str) -> None:
    assert response.status_code == status
    error = response.json()["error"]
    assert set(error) == {"code", "message", "request_id"}
    assert error["code"] == code
    assert error["request_id"] and error["message"]


@pytest.mark.parametrize("secret", ["", "short", " " * 32])
async def test_missing_signing_key(monkeypatch: pytest.MonkeyPatch, secret: str) -> None:
    monkeypatch.setenv("POSTGRES_PASSWORD", "unused")
    monkeypatch.setenv("JWT_SECRET", secret)
    with pytest.raises(ValueError, match="JWT_SECRET"):
        create_app()


async def test_bearer_docs_and_eval_off(client: AsyncClient) -> None:
    schema = (await client.get("/openapi.json")).json()
    assert schema["components"]["securitySchemes"]["HTTPBearer"]["scheme"] == "bearer"
    assert schema["paths"]["/api/auth/me"]["get"]["security"] == [{"HTTPBearer": []}]
    assert "/api/eval/actors" not in schema["paths"]
    assert_error(await client.post("/api/eval/actors", json={}), 404, "NOT_FOUND")


@pytest.mark.parametrize("header", ["", "Basic abc", "Bearer malformed"])
async def test_missing_or_invalid_bearer(client: AsyncClient, header: str) -> None:
    response = await client.get("/api/auth/me", headers={"Authorization": header})
    assert_error(response, 401, "UNAUTHORIZED")
    assert response.headers["www-authenticate"] == "Bearer"


@pytest.mark.parametrize(
    "case", ["expired", "no_exp", "issuer", "audience", "role", "subject", "signature", "algorithm"]
)
async def test_reject_bad_claims_before_database_access(client: AsyncClient, case: str) -> None:
    key = os.environ["JWT_SECRET"]
    claims: dict[str, object] = {
        "sub": str(uuid4()),
        "role": "rider",
        "iat": int(time()) - 60,
        "exp": int(time()) + 300,
        "aud": AUDIENCE,
        "iss": ISSUER,
    }
    if case == "expired":
        claims["exp"] = int(time()) - 1
    elif case == "no_exp":
        del claims["exp"]
    elif case == "issuer":
        claims["iss"] = "other-service"
    elif case == "audience":
        claims["aud"] = "other-api"
    elif case == "role":
        claims["role"] = "owner"
    elif case == "subject":
        claims["sub"] = "bad-id"
    elif case == "signature":
        key = secrets.token_hex(32)

    token = jwt.encode(claims, key, algorithm="HS512" if case == "algorithm" else "HS256")
    response = await client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert_error(response, 401, "UNAUTHORIZED")
    assert token not in response.text


@pytest.mark.parametrize("client", [True], indirect=True)
@pytest.mark.parametrize(
    "bad",
    [
        {"admins": 1},
        {"riders": -1},
        {"restaurants": True},
        {"customers": "2"},
        {"rider_capacity": 0},
        {"rider_capacity": 21},
        {"riders": 1001},
        {"near": {"lat": 91, "lng": 0}},
        {"near": {"lat": 0, "lng": -181}},
        {"near": {"lat": 0, "lng": 0, "role": "admin"}},
    ],
)
async def test_eval_validation(client: AsyncClient, bad: dict[str, object]) -> None:
    payload = {
        "riders": 1,
        "restaurants": 1,
        "customers": 2,
        "near": {"lat": 0, "lng": 0},
        "rider_capacity": 2,
    }
    response = await client.post("/api/eval/actors", json=payload | bad)
    assert_error(response, 422, "INVALID_INPUT")


async def test_login_validation_redacts_secrets(client: AsyncClient) -> None:
    data = {"username": "test", "password": "private-input", "role": "admin"}
    response = await client.post("/api/auth/login", json=data)
    assert_error(response, 422, "INVALID_INPUT")
    assert data["password"] not in response.text
