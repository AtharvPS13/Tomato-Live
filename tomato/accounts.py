"""Password login and console-only provisioning of persistent accounts."""

import argparse
from getpass import getpass
from typing import Literal

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import APIRouter, Request, Response
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Connection

from tomato.auth import Actor, Database, Role, SigningKey, issue_token, unauthorized
from tomato.config import Settings
from tomato.errors import ErrorResponse
from tomato.evaluation import Point
from tomato.rate_limits import login_ip

router = APIRouter(tags=["Identity"])
hasher = PasswordHasher(memory_cost=19456, time_cost=2, parallelism=1)
# Use the same verification work for unknown users and incorrect passwords.
dummy_hash = hasher.hash("unused")


class Credentials(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    username: str = Field(pattern=r"^[a-zA-Z0-9_.-]{1,64}$")
    password: SecretStr = Field(min_length=1, max_length=256)


class AccessToken(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"


@router.post("/api/auth/login", responses={s: {"model": ErrorResponse} for s in (401, 429)})
async def login(
    data: Credentials, db: Database, secret: SigningKey, response: Response, request: Request
) -> AccessToken:
    """Exchange credentials from a console-provisioned account for a one-hour token."""
    if limits := request.app.state.login_limits:
        limits.charge(await login_ip(request))
    async with db.connect() as conn:
        row = (
            await conn.execute(
                text("""
                    SELECT id, role, password_hash FROM actors
                    WHERE username = :username AND enabled AND NOT is_eval
                """),
                {"username": data.username},
            )
        ).one_or_none()

    try:
        async with request.app.state.login_slots:
            await run_in_threadpool(
                hasher.verify,
                row.password_hash if row else dummy_hash,
                data.password.get_secret_value(),
            )
    except VerifyMismatchError as exc:
        raise unauthorized() from exc
    if row is None:
        raise unauthorized()
    response.headers["Cache-Control"] = "no-store"
    return AccessToken(access_token=issue_token(Actor(id=row.id, role=row.role), secret))


def provision(
    conn: Connection,
    role: Role,
    credentials: Credentials,
    capacity: int = 1,
    pickup: Point | None = None,
) -> Actor:
    password = credentials.password.get_secret_value()
    if len(password) < 12:
        raise ValueError("Use at least 12 characters for a new password")
    if not 1 <= capacity <= 20:
        raise ValueError("Capacity must be between 1 and 20")
    if pickup is not None and role != Role.RESTAURANT:
        raise ValueError("Only restaurants have a pickup location")
    actor_id = conn.scalar(
        text("""
            INSERT INTO actors (role, username, password_hash, rider_capacity)
            VALUES (:role, :username, :password_hash, :capacity)
            ON CONFLICT (username) DO NOTHING RETURNING id
        """),
        {
            "role": role.value,
            "username": credentials.username,
            "password_hash": hasher.hash(password),
            "capacity": capacity if role == Role.RIDER else None,
        },
    )
    if actor_id is None:
        raise ValueError("Username already exists")
    if pickup is not None:
        conn.execute(
            text("""
                UPDATE actors SET origin = ST_SetSRID(ST_MakePoint(:lng, :lat), 4326)::geography
                WHERE id = :id
            """),
            {"id": actor_id, "lat": pickup.lat, "lng": pickup.lng},
        )
    return Actor(id=actor_id, role=role)


def main() -> None:
    parser = argparse.ArgumentParser(description="Create a Tomato Live account")
    parser.add_argument("role", type=Role, choices=list(Role))
    parser.add_argument("username")
    parser.add_argument("--capacity", type=int, default=1, help="Rider capacity")
    parser.add_argument("--pickup", nargs=2, type=float, metavar=("LAT", "LNG"))
    args = parser.parse_args()
    engine = create_engine(Settings().database_url, hide_parameters=True)
    try:
        pickup = Point(lat=args.pickup[0], lng=args.pickup[1]) if args.pickup else None
        credentials = Credentials(username=args.username, password=SecretStr(getpass()))
        with engine.begin() as conn:
            actor = provision(conn, args.role, credentials, args.capacity, pickup)
    except ValueError as exc:
        parser.error(str(exc))
    finally:
        engine.dispose()
    print(f"Created {actor.role} {actor.id}")


if __name__ == "__main__":
    main()
