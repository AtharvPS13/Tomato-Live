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
from sqlalchemy.ext.asyncio import AsyncConnection

from tomato.auth import Actor, Database, Role, SigningKey, issue_token, unauthorized
from tomato.catalog import MENUS
from tomato.config import Settings
from tomato.errors import ErrorResponse
from tomato.evaluation import Point
from tomato.rate_limits import login_ip

router = APIRouter(tags=["Identity"])
hasher = PasswordHasher(memory_cost=19456, time_cost=2, parallelism=1)
# Use the same verification work for unknown users and incorrect passwords.
dummy_hash = hasher.hash("unused")


# Explicit names are stable even if the menu order changes.
DEMO_PROFILES: dict[str, tuple[str, str | None]] = {
    "customer": ("customer", None),
    "restaurant": ("restaurant", "tawa"),
    "restaurant2": ("restaurant", "slice"),
    "restaurant3": ("restaurant", "idli"),
    "restaurant4": ("restaurant", "wok"),
    "restaurant5": ("restaurant", "dum"),
    "restaurant6": ("restaurant", "scoop"),
    "rider": ("rider", None),
}


@router.get("/api/auth/demo")
async def demo_profiles(request: Request, response: Response) -> dict[str, str]:
    """Only public demo aliases. The regular account directory is always private."""
    response.headers["Cache-Control"] = "no-store"
    if not request.app.state.enable_demo_store:
        return {}
    return {
        name: MENUS[key].name if key else role.title()
        for name, (role, key) in DEMO_PROFILES.items()
    }


async def seed_demo(conn: AsyncConnection) -> None:
    """Only on explicit opt-in. The login grammar reserves the demo: namespace."""
    # Never take over, reset or re-enable an account on restart.
    existing = set(await conn.scalars(text("SELECT username FROM actors WHERE is_demo")))
    for name, (role, key) in DEMO_PROFILES.items():
        username = "demo:" + name
        if username in existing:
            continue
        await conn.execute(
            text("""
                INSERT INTO actors (username, password_hash, role, is_demo, menu_key,
                                    rider_capacity, origin)
                VALUES (:username, :password, :role, true, :key,
                        CASE WHEN :role='rider' THEN 2 END,
                        CASE WHEN :role='restaurant'
                            THEN ST_SetSRID(ST_MakePoint(73.86,18.52),4326)::geography END)
                ON CONFLICT (username) DO NOTHING
            """),
            {
                "username": username,
                "password": await run_in_threadpool(hasher.hash, "1234"),
                "role": role,
                "key": key,
            },
        )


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
        peer = await login_ip(request)
        # A shared ingress must not let one public demo role exhaust all others.
        # Keep unknown usernames in a single bucket so rotating names cannot evade it.
        if request.app.state.enable_demo_store and data.username in DEMO_PROFILES:
            peer += "/" + data.username
        limits.charge(peer)
    async with db.connect() as conn:
        row = (
            await conn.execute(
                text("""
                    SELECT id, role, password_hash, is_demo FROM actors
                    WHERE NOT is_eval AND (
                        (username=:username AND NOT is_demo)
                        OR (:demo AND username=:alias AND is_demo)
                    ) AND enabled
                    ORDER BY is_demo LIMIT 1
                """),
                {
                    "username": data.username,
                    "alias": "demo:" + data.username,
                    "demo": request.app.state.enable_demo_store,
                },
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
    return AccessToken(
        access_token=issue_token(Actor(id=row.id, role=row.role), secret, demo=row.is_demo)
    )


def provision(
    conn: Connection,
    role: Role,
    credentials: Credentials,
    capacity: int = 1,
    pickup: Point | None = None,
    menu_key: str | None = None,
) -> Actor:
    password = credentials.password.get_secret_value()
    if len(password) < 12:
        raise ValueError("Use at least 12 characters for a new password")
    if not 1 <= capacity <= 20:
        raise ValueError("Capacity must be between 1 and 20")
    if pickup is not None and role != Role.RESTAURANT:
        raise ValueError("Only restaurants have a pickup location")
    if menu_key is not None and (menu_key not in MENUS or pickup is None):
        raise ValueError("Choose a valid restaurant menu and pickup")
    actor_id = conn.scalar(
        text("""
            INSERT INTO actors (role, username, password_hash, rider_capacity, menu_key)
            VALUES (:role, :username, :password_hash, :capacity, :menu_key)
            ON CONFLICT (username) DO NOTHING RETURNING id
        """),
        {
            "role": role.value,
            "username": credentials.username,
            "password_hash": hasher.hash(password),
            "capacity": capacity if role == Role.RIDER else None,
            "menu_key": menu_key,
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
    parser.add_argument("--menu", choices=list(MENUS))
    args = parser.parse_args()
    engine = create_engine(Settings().database_url, hide_parameters=True)
    try:
        pickup = Point(lat=args.pickup[0], lng=args.pickup[1]) if args.pickup else None
        credentials = Credentials(username=args.username, password=SecretStr(getpass()))
        with engine.begin() as conn:
            actor = provision(conn, args.role, credentials, args.capacity, pickup, args.menu)
    except ValueError as exc:
        parser.error(str(exc))
    finally:
        engine.dispose()
    print(f"Created {actor.role} {actor.id}")


if __name__ == "__main__":
    main()
