import os
import secrets
from collections.abc import Iterator
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from psycopg.errors import InsufficientPrivilege
from pydantic import SecretStr
from sqlalchemy import Connection, create_engine, text
from sqlalchemy.exc import IntegrityError, ProgrammingError

from tomato.accounts import Credentials, provision
from tomato.auth import Actor, Role, issue_token
from tomato.config import Settings

pytestmark = [
    pytest.mark.integration,
    pytest.mark.anyio,
    pytest.mark.skipif(os.environ.get("RUN_INTEGRATION") != "1", reason="requires PostGIS"),
]
fixture_request = {
    "riders": 100,
    "customers": 2,
    "restaurants": 1,
    "near": {"lat": 18.52, "lng": 73.86},
    "rider_capacity": 2,
}


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def database() -> Iterator[Connection]:
    engine = create_engine(Settings().database_url, hide_parameters=True)
    with engine.connect() as conn:
        yield conn
    engine.dispose()


def test_only_provisioning_can_write_slots(database: Connection) -> None:
    password = SecretStr(secrets.token_urlsafe(24))
    rider = provision(database, Role.RIDER, Credentials(username=uuid4().hex, password=password), 2)
    customer = provision(
        database, Role.CUSTOMER, Credentials(username=uuid4().hex, password=password)
    )
    slots = text("SELECT slot_no FROM rider_slots WHERE rider_id = :id ORDER BY slot_no")
    assert list(database.scalars(slots, {"id": rider.id})) == [1, 2]
    assert list(database.scalars(slots, {"id": customer.id})) == []

    for sql, actor_id in [
        ("INSERT INTO rider_slots (rider_id, slot_no) VALUES (:id, 1)", customer.id),
        ("INSERT INTO rider_slots (rider_id, slot_no) VALUES (:id, 3)", rider.id),
        ("UPDATE rider_slots SET slot_no = 3 WHERE rider_id = :id AND slot_no = 2", rider.id),
        ("DELETE FROM rider_slots WHERE rider_id = :id", rider.id),
        ("UPDATE actors SET rider_capacity = 3 WHERE id = :id", rider.id),
    ]:
        with pytest.raises(ProgrammingError) as error, database.begin_nested():
            database.execute(text(sql), {"id": actor_id})
        assert isinstance(error.value.orig, InsufficientPrivilege)

    database.execute(text("DELETE FROM actors WHERE id = :id"), {"id": rider.id})
    assert list(database.scalars(slots, {"id": rider.id})) == []


@pytest.mark.parametrize(
    ("role", "capacity"),
    [("customer", 1), ("restaurant", 2), ("rider", None), ("rider", 0), ("rider", 21)],
)
def test_invalid_capacity_at_insert(database: Connection, role: str, capacity: int | None) -> None:
    with pytest.raises(IntegrityError, match="valid_rider_capacity"):
        database.execute(
            text("""
                INSERT INTO actors (role, rider_capacity, is_eval, origin)
                VALUES (:role, :capacity, true, ST_SetSRID(ST_MakePoint(0, 0), 4326))
            """),
            {"role": role, "capacity": capacity},
        )


@pytest.mark.parametrize("client", [True], indirect=True)
async def test_eval_contract_and_ownership(client: AsyncClient, database: Connection) -> None:
    response = await client.post("/api/eval/actors", json=fixture_request)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    batch = response.json()
    assert set(batch) == {"riders", "customers", "restaurants"}
    ids = [UUID(item["id"]) for group in batch.values() for item in group]
    try:
        assert len(set(ids)) == 103
        for group in batch:
            assert len(batch[group]) == fixture_request[group]
            fields = {"id", "token", "capacity"} if group == "riders" else {"id", "token"}
            assert all(set(item) == fields for item in batch[group])
            item = batch[group][0]
            headers = bearer(item["token"])
            expected = {"id": item["id"], "role": group[:-1]}
            assert (await client.get("/api/auth/me", headers=headers)).json() == expected
            own = await client.get(f"/api/actors/{item['id']}", headers=headers)
            assert own.json() == expected
            other = await client.get(f"/api/actors/{batch['customers'][1]['id']}", headers=headers)
            assert other.status_code == 403
            assert other.json()["error"]["code"] == "FORBIDDEN"
        assert all(item["capacity"] == 2 for item in batch["riders"])
        assert (
            database.scalar(
                text("SELECT count(*) FROM rider_slots WHERE rider_id = ANY(:ids)"), {"ids": ids}
            )
            == 200
        )
        assert (
            database.scalar(
                text("""
                SELECT count(*) FROM actors WHERE id = ANY(:ids)
                AND is_eval AND ST_X(origin::geometry) = 73.86 AND ST_Y(origin::geometry) = 18.52
            """),
                {"ids": ids},
            )
            == 103
        )

        rider = batch["riders"][0]
        admin_claim = issue_token(
            Actor(id=UUID(rider["id"]), role=Role.ADMIN), SecretStr(os.environ["JWT_SECRET"])
        )
        assert (await client.get("/api/auth/me", headers=bearer(admin_claim))).status_code == 401

        database.execute(
            text("UPDATE actors SET enabled=false WHERE id=:id"), {"id": UUID(rider["id"])}
        )
        database.commit()
        disabled = await client.get("/api/auth/me", headers=bearer(rider["token"]))
        assert disabled.status_code == 401
    finally:
        database.execute(text("DELETE FROM actors WHERE id = ANY(:ids)"), {"ids": ids})
        database.commit()


@pytest.mark.parametrize("client", [True], indirect=True)
async def test_empty_groups(client: AsyncClient) -> None:
    empty = fixture_request | {"riders": 0, "restaurants": 0, "customers": 0}
    response = await client.post("/api/eval/actors", json=empty)
    assert response.json() == {"riders": [], "restaurants": [], "customers": []}


async def test_existing_eval_token_when_disabled(client: AsyncClient, database: Connection) -> None:
    actor_id = database.scalar(
        text("""
            INSERT INTO actors (role, is_eval, origin)
            VALUES ('customer', true, ST_SetSRID(ST_MakePoint(0, 0), 4326))
            RETURNING id
        """)
    )
    database.commit()
    try:
        token = issue_token(
            Actor(id=actor_id, role=Role.CUSTOMER), SecretStr(os.environ["JWT_SECRET"])
        )
        response = await client.get("/api/auth/me", headers=bearer(token))
        assert response.status_code == 401
    finally:
        database.execute(text("DELETE FROM actors WHERE id=:id"), {"id": actor_id})
        database.commit()


async def test_console_admin_login(client: AsyncClient, database: Connection) -> None:
    password = secrets.token_urlsafe(24)
    account = Credentials(username=uuid4().hex, password=SecretStr(password))
    admin = provision(database, Role.ADMIN, account)
    customer = provision(
        database, Role.CUSTOMER, account.model_copy(update={"username": uuid4().hex})
    )
    database.commit()
    try:
        for username in (account.username, uuid4().hex):
            bad = await client.post(
                "/api/auth/login", json={"username": username, "password": "incorrect"}
            )
            assert bad.status_code == 401
        login = await client.post(
            "/api/auth/login", json={"username": account.username, "password": password}
        )
        assert login.status_code == 200
        assert login.json()["token_type"] == "bearer"
        headers = bearer(login.json()["access_token"])
        assert (await client.get("/api/auth/me", headers=headers)).json() == admin.model_dump(
            mode="json"
        )
        other = await client.get(f"/api/actors/{customer.id}", headers=headers)
        assert other.json() == customer.model_dump(mode="json")
    finally:
        database.execute(
            text("DELETE FROM actors WHERE id = ANY(:ids)"), {"ids": [admin.id, customer.id]}
        )
        database.commit()


@pytest.mark.parametrize("enabled", [True, False])
async def test_login_budget_precedes_verification(
    monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    from argon2 import PasswordHasher
    from argon2.exceptions import VerifyMismatchError
    from httpx import ASGITransport

    from tomato.api import create_app
    from tomato.rate_limits import Buckets

    monkeypatch.setenv("ENABLE_RATE_LIMITS", str(enabled))
    app = create_app()
    now = 0.0
    if enabled:
        assert app.state.login_limits is not None
        app.state.login_limits = Buckets(10, clock=lambda: now)
    calls = 0

    def verify(self: PasswordHasher, encoded: str, password: str) -> None:
        nonlocal calls
        calls += 1
        raise VerifyMismatchError

    monkeypatch.setattr(PasswordHasher, "verify", verify)
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        for i in range(12):
            reply = await client.post(
                "/api/auth/login",
                json={"username": uuid4().hex, "password": "incorrect"},
                headers={"X-Forwarded-For": f"10.0.0.{i}", "X-Tomato-Client-IP": f"10.0.0.{i}"},
            )
            if enabled and i >= 10:
                assert reply.status_code == 429
                assert reply.json()["error"]["code"] == "TOO_MANY_REQUESTS"
                assert reply.headers["Retry-After"] == "6"
            else:
                assert reply.status_code == 401
        assert calls == (10 if enabled else 12)
        now += 6
        reply = await client.post("/api/auth/login", json={"username": "bad", "password": "wrong"})
        assert reply.status_code == 401
