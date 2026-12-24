"""Order creation, ownership and transitions shared by the API and payment handler."""

import asyncio
import hashlib
import random
from collections.abc import Awaitable, Callable
from typing import Annotated, Final, Literal, Self
from uuid import UUID, uuid4

import psycopg
from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import text

from tomato.auth import Commands, CurrentActor, Database, Role, TokenClaims, unauthorized
from tomato.errors import ErrorResponse
from tomato.evaluation import Point

router = APIRouter(
    prefix="/api/orders",
    tags=["Orders"],
    responses={status: {"model": ErrorResponse} for status in (401, 403, 404, 409, 503)},
)
Amount = Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]
Stage = Literal["PLACED", "ACCEPTED", "READY", "PICKED_UP", "DELIVERED", "CANCELLED"]


class CreateOrder(BaseModel):
    model_config = ConfigDict(extra="forbid")
    restaurant_id: UUID
    delivery: Point
    total: Amount = Field(description="Total in integer minor units for the mock order")


class Order(BaseModel):
    id: UUID
    status: Stage
    total: int
    payment_status: Literal["PENDING", "PAID"]
    version: int


class StatusChange(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    status: Stage
    reason: str | None = Field(default=None, min_length=1, max_length=500, pattern=r"^[^\x00]+$")

    @model_validator(mode="after")
    def check_reason(self) -> Self:
        if (self.status == "CANCELLED") != (self.reason is not None):
            raise ValueError("Supply a reason only when cancelling an order")
        return self


async def retry_aborted[T](operation: Callable[[], Awaitable[T]]) -> T:
    """Retry the whole transaction only after PostgreSQL aborts a lock wait or deadlock."""
    for attempt in range(3):
        try:
            return await operation()
        except psycopg.Error as exc:
            if exc.sqlstate not in {"40P01", "55P03"} or attempt == 2:
                raise
            await asyncio.sleep(random.uniform(0.01, 0.05))
    raise AssertionError("unreachable")


# Only a live customer and a valid pickup may claim a new key. Replays
# use the stored response even if the restaurant is no longer available.
PLACE: Final = """
    WITH account AS (
        SELECT id, role FROM actors
        WHERE id=%(customer)s AND role=%(role)s AND enabled
            AND (NOT is_eval OR %(enable_eval)s)
    ), shop AS (
        SELECT id, origin FROM actors
        WHERE id=%(restaurant)s AND role='restaurant' AND enabled
            AND origin IS NOT NULL AND (NOT is_eval OR %(enable_eval)s)
    ), claimed AS (
        INSERT INTO order_requests (customer_id, request_key, digest, order_id, response)
        SELECT account.id, %(key)s, %(digest)s, %(id)s, CAST(%(response)s AS jsonb)
        FROM account CROSS JOIN shop WHERE account.role='customer'
        ON CONFLICT (customer_id, request_key) DO NOTHING RETURNING order_id, customer_id
    ), placed AS (
        INSERT INTO orders (id, customer_id, restaurant_id, pickup, dropoff, total)
        SELECT claimed.order_id, claimed.customer_id, shop.id, shop.origin,
               ST_SetSRID(ST_MakePoint(%(lng)s, %(lat)s), 4326)::geography, %(total)s
        FROM shop CROSS JOIN claimed
        RETURNING id, version, customer_id
    ), logged AS (
        INSERT INTO order_events (order_id, version, kind, actor_id)
        SELECT id, version, 'PLACED', customer_id FROM placed
    )
    SELECT EXISTS(SELECT FROM account) AS authorized, EXISTS(SELECT FROM placed) AS inserted
"""


@router.post("", status_code=201)
async def create_order(
    data: CreateOrder,
    actor: TokenClaims,
    db: Commands,
    request: Request,
    idempotency_key: Annotated[str, Header(pattern=r"^[!-~]{1,255}$")],
) -> Order:
    """Submit one customer order. Reuse the same key and input to replay its original response."""
    if len(request.headers.getlist("idempotency-key")) != 1:
        raise HTTPException(422, "Supply one Idempotency-Key")
    key = {"customer": actor.id, "key": idempotency_key}
    digest = hashlib.sha256(data.model_dump_json().encode()).digest()
    order = Order(
        id=uuid4(), total=data.total, status="PLACED", payment_status="PENDING", version=1
    )

    async def place() -> Order:
        (row,) = await db.query(
            PLACE,
            {
                **key,
                "id": order.id,
                "role": actor.role.value,
                "digest": digest,
                "response": order.model_dump_json(),
                "restaurant": data.restaurant_id,
                "total": data.total,
                "lat": data.delivery.lat,
                "lng": data.delivery.lng,
                "enable_eval": request.app.state.enable_eval,
            },
        )
        if not row["authorized"]:
            raise unauthorized()
        actor.require_role(Role.CUSTOMER)
        if row["inserted"]:
            return order

        # A fresh snapshot sees a concurrent key winner after its commit.
        prior = await db.query(
            """
            SELECT digest, response FROM order_requests
            WHERE customer_id=%(customer)s AND request_key=%(key)s
            """,
            {**key},
        )
        if not prior:
            raise HTTPException(404, "Restaurant or pickup location unavailable")
        if prior[0]["digest"] != digest:
            raise HTTPException(409, "Idempotency key already used for different input")
        return Order.model_validate(prior[0]["response"])

    return await retry_aborted(place)


@router.get("/{order_id}")
async def read_order(order_id: UUID, actor: CurrentActor, db: Database) -> Order:
    """Read as the customer, owning restaurant, assigned rider or admin."""
    async with db.connect() as conn:
        result = await conn.execute(
            text("""
                SELECT id, status, total, payment_status, version,
                       customer_id, restaurant_id, rider_id
                FROM order_tracking WHERE id = :id
            """),
            {"id": order_id},
        )
        row = result.mappings().one_or_none()
    if actor.role == Role.RIDER and (row is None or row["rider_id"] != actor.id):
        raise HTTPException(403, "Access denied")
    if row is None:
        raise HTTPException(404, "Order not found")
    if actor.role != Role.ADMIN and actor.id not in (
        row["customer_id"],
        row["restaurant_id"],
        row["rider_id"],
    ):
        raise HTTPException(403, "Access denied")
    return Order.model_validate(row)


TRANSITION: Final = """
    SELECT transition_order(
        %(id)s, %(actor)s, %(role)s, %(enable_eval)s, %(target)s, %(reason)s
    ) AS outcome
"""
CONFLICTS = {
    "transition": "Invalid order transition or payment pending",
    "cancel": "Order can no longer be cancelled",
    "reservation": "Reservation changed",
}


@router.post("/{order_id}/status")
async def change_status(
    order_id: UUID, data: StatusChange, actor: TokenClaims, db: Commands, request: Request
) -> Order:
    """Advance one stage or cancel before pickup with a reason."""
    params: dict[str, object] = {
        "id": order_id,
        "actor": actor.id,
        "role": actor.role.value,
        "enable_eval": request.app.state.enable_eval,
        "target": data.status,
        "reason": data.reason,
    }

    async def advance() -> Order:
        # One PostgreSQL transaction. No lock survives the client round trip.
        (row,) = await db.query(TRANSITION, params)
        result = row["outcome"]
        error = result.get("error")
        if error == "credentials":
            raise unauthorized()
        if error == "missing":
            raise HTTPException(404, "Order not found")
        if error == "denied":
            raise HTTPException(403, "Access denied")
        if error:
            raise HTTPException(409, CONFLICTS[error])
        return Order.model_validate(result)

    return await retry_aborted(advance)
