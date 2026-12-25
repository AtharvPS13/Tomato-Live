from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Annotated
from uuid import UUID

import jwt
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from tomato.commands import CommandPool
from tomato.errors import ErrorResponse

ISSUER = "tomato-live"
AUDIENCE = "tomato-api"
DEMO_AUDIENCE = "tomato-demo"
TOKEN_LIFETIME = timedelta(hours=1)
bearer = HTTPBearer(
    auto_error=False,
    bearerFormat="JWT",
    description="Use the access token from /api/auth/login or an evaluation actor token.",
)


class Role(StrEnum):
    CUSTOMER = "customer"
    RESTAURANT = "restaurant"
    RIDER = "rider"
    ADMIN = "admin"


class Actor(BaseModel):
    id: UUID
    role: Role

    def require_role(self, *allowed: Role) -> None:
        if self.role not in allowed:
            raise HTTPException(403, "Access denied")


def issue_token(actor: Actor, secret: SecretStr, *, demo: bool = False) -> str:
    now = datetime.now(UTC)
    return jwt.encode(
        {
            "sub": str(actor.id),
            "role": actor.role.value,
            "iat": now,
            "exp": now + TOKEN_LIFETIME,
            "iss": ISSUER,
            "aud": DEMO_AUDIENCE if demo else AUDIENCE,
        },
        secret.get_secret_value(),
        algorithm="HS256",
    )


def unauthorized() -> HTTPException:
    return HTTPException(
        401, "Missing or invalid credentials", headers={"WWW-Authenticate": "Bearer"}
    )


def decode_token(token: str, secret: SecretStr, *, allow_demo: bool = False) -> tuple[Actor, int]:
    try:
        claims = jwt.decode(
            token,
            secret.get_secret_value(),
            algorithms=["HS256"],
            issuer=ISSUER,
            audience=[AUDIENCE, DEMO_AUDIENCE] if allow_demo else AUDIENCE,
            options={"require": ["exp", "iat", "sub", "role", "iss", "aud"]},
        )
        actor = Actor.model_validate({"id": claims["sub"], "role": claims["role"]})
        return actor, int(claims["exp"])
    except (jwt.InvalidTokenError, ValueError, TypeError, OverflowError) as exc:
        raise unauthorized() from exc


async def get_engine(request: Request) -> AsyncEngine:
    engine: AsyncEngine = request.app.state.engine
    return engine


async def get_commands(request: Request) -> CommandPool:
    """Only for operations that are atomic in a single SQL statement."""
    engine: CommandPool = request.app.state.commands
    return engine


async def get_secret(request: Request) -> SecretStr:
    secret: SecretStr = request.app.state.jwt_secret
    return secret


Commands = Annotated[CommandPool, Depends(get_commands)]
Database = Annotated[AsyncEngine, Depends(get_engine)]
SigningKey = Annotated[SecretStr, Depends(get_secret)]


async def find_actor(db: AsyncEngine, actor_id: UUID, enable_eval: bool) -> Actor | None:
    async with db.connect() as conn:
        role = await conn.scalar(
            text("""
                SELECT role FROM actors
                WHERE id = :id AND enabled AND (NOT is_eval OR :enable_eval)
            """),
            {"id": actor_id, "enable_eval": enable_eval},
        )
    return Actor(id=actor_id, role=Role(role)) if role else None


async def token_claims(
    request: Request,
    secret: SigningKey,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> Actor:
    if credentials is None:
        raise unauthorized()
    actor, request.state.token_expiry = decode_token(
        credentials.credentials, secret, allow_demo=request.app.state.enable_demo_store
    )
    return actor


# The caller must also check active account and evaluation scope in the database.
TokenClaims = Annotated[Actor, Depends(token_claims)]


async def current_actor(request: Request, db: Database, actor: TokenClaims) -> Actor:
    current = await find_actor(db, actor.id, request.app.state.enable_eval)
    if current != actor:
        raise unauthorized()
    return actor


CurrentActor = Annotated[Actor, Depends(current_actor)]
router = APIRouter(tags=["Identity"], responses={401: {"model": ErrorResponse}})


@router.get("/api/auth/me")
async def who_am_i(actor: CurrentActor) -> Actor:
    """Return the identity associated with the current bearer token."""
    return actor


@router.get(
    "/api/actors/{actor_id}",
    responses={403: {"model": ErrorResponse}, 404: {"model": ErrorResponse}},
)
async def read_actor(actor_id: UUID, actor: CurrentActor, db: Database, request: Request) -> Actor:
    """Only the account owner or an admin can read an actor."""
    if actor.id == actor_id:
        return actor
    actor.require_role(Role.ADMIN)
    result = await find_actor(db, actor_id, request.app.state.enable_eval)
    if result is None:
        raise HTTPException(404, "Actor not found")
    return result
