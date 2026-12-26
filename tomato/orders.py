"""Order creation, ownership and transitions shared by the API and payment handler."""

import asyncio
import base64
import hashlib
import hmac
import random
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Annotated, Final, Literal, Self
from uuid import UUID, uuid4

import psycopg
from fastapi import APIRouter, Header, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import text

from tomato.auth import (
    Commands,
    CurrentActor,
    Database,
    Role,
    SigningKey,
    TokenClaims,
    unauthorized,
)
from tomato.catalog import MENUS, Basket, MenuOrder, quote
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


class Ticket(Order):
    placed_at: datetime
    basket: Basket | None
    demo: bool


class OrderPage(BaseModel):
    orders: list[Ticket]
    next_before: UUID | None
    restaurant: str | None


class StatusChange(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    status: Stage
    reason: str | None = Field(default=None, min_length=1, max_length=500, pattern=r"^[^\x00]+$")
    handoff_code: str | None = Field(default=None, pattern=r"^[A-Za-z2-7]{10}$")

    @model_validator(mode="after")
    def check_reason(self) -> Self:
        if (self.status == "CANCELLED") != (self.reason is not None):
            raise ValueError("Supply a reason only when cancelling an order")
        if self.handoff_code is not None and self.status != "DELIVERED":
            raise ValueError("Supply a handoff code only when delivering an order")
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
        SELECT id, role, is_demo, is_eval FROM actors
        WHERE id=%(customer)s AND role=%(role)s AND enabled
            AND (NOT is_eval OR %(enable_eval)s)
    ), shop AS (
        SELECT id, origin, is_demo, is_eval FROM actors
        WHERE id=%(restaurant)s AND role='restaurant' AND enabled
            AND origin IS NOT NULL AND (NOT is_eval OR %(enable_eval)s)
            AND menu_key IS NOT DISTINCT FROM CAST(%(menu)s AS text)
    ), claimed AS (
        INSERT INTO order_requests (customer_id, request_key, digest, order_id, response)
        SELECT account.id, %(key)s, %(digest)s, %(id)s, CAST(%(response)s AS jsonb)
        FROM account JOIN shop USING (is_demo, is_eval) WHERE account.role='customer'
        ON CONFLICT (customer_id, request_key) DO NOTHING RETURNING order_id, customer_id
    ), placed AS (
        INSERT INTO orders (id, customer_id, restaurant_id, pickup, dropoff, total, basket)
        SELECT claimed.order_id, claimed.customer_id, shop.id, shop.origin,
               ST_SetSRID(ST_MakePoint(%(lng)s, %(lat)s), 4326)::geography, %(total)s,
               CAST(%(basket)s AS jsonb)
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
    data: CreateOrder | MenuOrder,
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
    basket = None
    menu = None
    if isinstance(data, MenuOrder):
        menu = data.menu_key
        basket, total = quote(data)
    else:
        total = data.total
    order = Order(id=uuid4(), total=total, status="PLACED", payment_status="PENDING", version=1)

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
                "total": total,
                "menu": menu,
                "basket": basket.model_dump_json() if basket else None,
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


@router.get("")
async def list_orders(
    actor: CurrentActor,
    db: Database,
    response: Response,
    before: UUID | None = None,
    active: bool = False,
) -> OrderPage:
    """Newest first for the authenticated kitchen or customer. Cursor is scoped to its owner."""
    response.headers["Cache-Control"] = "private, no-store"
    actor.require_role(Role.CUSTOMER, Role.RESTAURANT)
    column = "restaurant_id" if actor.role == Role.RESTAURANT else "customer_id"
    filters = [f"o.{column}=:actor"]
    if active:
        filters.append("o.status NOT IN ('CANCELLED','DELIVERED')")
    if before:
        filters.append(
            f"(o.placed_at,o.id) < (SELECT placed_at,id FROM orders "
            f"WHERE id=:before AND {column}=:actor)"
        )
    # The lateral join returns the kitchen name even when it has no tickets.
    async with db.connect() as conn:
        rows = (
            (
                await conn.execute(
                    text(f"""
                SELECT a.menu_key, a.is_demo AS demo, page.* FROM actors a
                LEFT JOIN LATERAL (
                    SELECT o.id, o.placed_at, o.status, o.payment_status, o.version,
                           o.total, o.basket FROM orders o
                    WHERE {" AND ".join(filters)}
                    ORDER BY o.placed_at DESC, o.id DESC LIMIT 21
                ) page ON true WHERE a.id=:actor AND a.enabled
                ORDER BY page.placed_at DESC, page.id DESC
            """),
                    {"actor": actor.id, "before": before},
                )
            )
            .mappings()
            .all()
        )
    if not rows:
        raise unauthorized()
    menu = MENUS.get(rows[0]["menu_key"])
    tickets = [Ticket.model_validate(r) for r in rows[:20] if r["id"]]
    return OrderPage(
        orders=tickets,
        next_before=tickets[-1].id if len(rows) > 20 else None,
        restaurant=menu.name if menu else None,
    )


@router.get("/{order_id}")
async def read_order(
    order_id: UUID, actor: CurrentActor, db: Database, response: Response
) -> Ticket:
    """Read as the customer, owning restaurant, assigned rider or admin."""
    response.headers["Cache-Control"] = "private, no-store"
    async with db.connect() as conn:
        result = await conn.execute(
            text("""
                SELECT o.id, o.status, o.total, o.payment_status, o.version, o.placed_at,
                       o.basket, r.is_demo AS demo, o.customer_id, o.restaurant_id, t.rider_id
                FROM orders o JOIN order_tracking t ON t.id=o.id
                JOIN actors r ON r.id=o.restaurant_id WHERE o.id = :id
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
    ticket = Ticket.model_validate(row)
    if actor.role == Role.RIDER:
        # Basket lines belong to the kitchen and customer, not the courier.
        ticket.basket = None
    return ticket


class HandoffCode(BaseModel):
    code: str


def delivery_code(order_id: UUID, secret: SigningKey) -> str:
    # Domain separation and the full order UUID keep codes independent of JWTs and orders.
    digest = hmac.digest(
        secret.get_secret_value().encode(), b"tomato:delivery:v1:" + order_id.bytes, "sha256"
    )
    return base64.b32encode(digest)[:10].decode("ascii")


@router.get("/{order_id}/handoff", response_model=HandoffCode)
async def handoff(
    order_id: UUID,
    actor: TokenClaims,
    db: Commands,
    request: Request,
    response: Response,
    secret: SigningKey,
) -> HandoffCode:
    """Only the owning customer can obtain the code after pickup."""
    if not request.app.state.enable_handoff_code:
        raise HTTPException(404, "Delivery confirmation is disabled")
    actor.require_role(Role.CUSTOMER)
    rows = await db.query(
        """
        SELECT a.is_eval, EXISTS (
            SELECT FROM orders WHERE id=%(id)s AND customer_id=a.id
                AND status='PICKED_UP' AND payment_status='PAID'
        ) AS available
        FROM actors a WHERE a.id=%(actor)s AND a.role='customer' AND a.enabled
            AND (NOT a.is_eval OR %(enable_eval)s)
        """,
        {"id": order_id, "actor": actor.id, "enable_eval": request.app.state.enable_eval},
    )
    if not rows:
        raise unauthorized()
    if request.app.state.enable_judging and rows[0]["is_eval"]:
        raise HTTPException(404, "Delivery confirmation is disabled")
    if not rows[0]["available"]:
        raise HTTPException(403, "Access denied")
    response.headers["Cache-Control"] = "private, no-store"
    return HandoffCode(code=delivery_code(order_id, secret))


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
    order_id: UUID,
    data: StatusChange,
    actor: TokenClaims,
    db: Commands,
    request: Request,
    secret: SigningKey,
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

    if request.app.state.enable_handoff_code and data.status == "DELIVERED":
        actor.require_role(Role.RIDER)
        if not hmac.compare_digest(
            (data.handoff_code or "").upper(), delivery_code(order_id, secret)
        ):
            # Failed verification cannot mutate an order. Check the caller before
            # exposing the retryable input error. A correct code still goes through
            # the ordinary atomic transition, which rechecks ownership and stage.
            rows = await db.query(
                """
                SELECT a.is_eval, EXISTS(
                    SELECT FROM offers f JOIN orders o ON o.id=f.order_id
                    WHERE f.order_id=%(id)s AND f.rider_id=a.id
                        AND f.state='ASSIGNED' AND o.status='PICKED_UP'
                ) AS assigned
                FROM actors a WHERE a.id=%(actor)s AND a.role='rider' AND a.enabled
                    AND (NOT a.is_eval OR %(enable_eval)s)
                """,
                params,
            )
            if not rows:
                raise unauthorized()
            if not rows[0]["assigned"]:
                raise HTTPException(403, "Access denied")
            # A standard evaluator delivery carries no code. Scope comes from
            # the assigned rider's account, never a field in the request.
            if not (
                request.app.state.enable_judging
                and rows[0]["is_eval"]
                and data.handoff_code is None
            ):
                raise HTTPException(422, "Delivery confirmation code is required or invalid")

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
