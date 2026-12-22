"""Order creation, ownership and transitions shared by the API and payment handler."""

import asyncio
import hashlib
import random
from collections.abc import Awaitable, Callable
from typing import Annotated, Literal, Self
from uuid import UUID, uuid4

from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import RowMapping, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from tomato.auth import Actor, CurrentActor, Database, Role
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


async def transact[T](db: AsyncEngine, operation: Callable[[AsyncConnection], Awaitable[T]]) -> T:
    """Retry the whole transaction only after PostgreSQL aborts a lock wait or deadlock."""
    for attempt in range(3):
        try:
            async with db.begin() as conn:
                await conn.execute(text("SET LOCAL lock_timeout = '1s'"))
                return await operation(conn)
        except DBAPIError as exc:
            if getattr(exc.orig, "sqlstate", None) not in {"40P01", "55P03"} or attempt == 2:
                raise
            await asyncio.sleep(random.uniform(0.01, 0.05))
    raise AssertionError("unreachable")


async def record_event(
    conn: AsyncConnection, order: Order, kind: str, actor_id: UUID | None
) -> None:
    await conn.execute(
        text("""
            INSERT INTO order_events (order_id, version, kind, actor_id)
            VALUES (:id, :version, :kind, :actor_id)
        """),
        {"id": order.id, "version": order.version, "kind": kind, "actor_id": actor_id},
    )


async def lock_order(
    conn: AsyncConnection, order_id: UUID, *, rider_id: UUID | None = None
) -> RowMapping:
    # A rider must have an active assignment even to lock this order.
    result = await conn.execute(
        text("""
            SELECT id, customer_id, restaurant_id, status, total, payment_status, version
            FROM orders WHERE id = :id AND (
                CAST(:rider AS uuid) IS NULL OR EXISTS (
                    SELECT 1 FROM offers WHERE order_id = orders.id
                        AND rider_id = :rider AND state = 'ASSIGNED'
                )
            ) FOR UPDATE
        """),
        {"id": order_id, "rider": rider_id},
    )
    row = result.mappings().one_or_none()
    if row is None:
        if rider_id is not None:
            raise HTTPException(403, "Access denied")
        raise HTTPException(404, "Order not found")
    return row


@router.post("", status_code=201)
async def create_order(
    data: CreateOrder,
    actor: CurrentActor,
    db: Database,
    request: Request,
    idempotency_key: Annotated[str, Header(pattern=r"^[!-~]{1,255}$")],
) -> Order:
    """Submit one customer order. Reuse the same key and input to replay its original response."""
    actor.require_role(Role.CUSTOMER)
    if len(request.headers.getlist("idempotency-key")) != 1:
        raise HTTPException(422, "Supply one Idempotency-Key")
    key = {"customer": actor.id, "key": idempotency_key}
    digest = hashlib.sha256(data.model_dump_json().encode()).digest()
    order = Order(
        id=uuid4(), total=data.total, status="PLACED", payment_status="PENDING", version=1
    )

    async def place(conn: AsyncConnection) -> Order:
        claimed = await conn.scalar(
            text("""
                INSERT INTO order_requests (customer_id, request_key, digest, order_id, response)
                VALUES (:customer, :key, :digest, :id, CAST(:response AS jsonb))
                ON CONFLICT (customer_id, request_key) DO NOTHING RETURNING order_id
            """),
            {**key, "id": order.id, "digest": digest, "response": order.model_dump_json()},
        )
        if claimed is None:
            # A separate READ COMMITTED statement sees the winner after its commit.
            prior = (
                await conn.execute(
                    text("""
                    SELECT digest, response FROM order_requests
                    WHERE customer_id = :customer AND request_key = :key
                """),
                    key,
                )
            ).one()
            if prior.digest != digest:
                raise HTTPException(409, "Idempotency key already used for different input")
            return Order.model_validate(prior.response)

        inserted = await conn.scalar(
            text("""
                INSERT INTO orders (id, customer_id, restaurant_id, pickup, dropoff, total)
                SELECT :id, :customer, id, origin,
                       ST_SetSRID(ST_MakePoint(:lng, :lat), 4326)::geography, :total
                FROM actors WHERE id = :restaurant AND role = 'restaurant' AND enabled
                    AND origin IS NOT NULL AND (NOT is_eval OR :enable_eval)
                RETURNING id
            """),
            {
                "id": order.id,
                "customer": actor.id,
                "restaurant": data.restaurant_id,
                "total": data.total,
                "lat": data.delivery.lat,
                "lng": data.delivery.lng,
                "enable_eval": request.app.state.enable_eval,
            },
        )
        if inserted is None:
            raise HTTPException(404, "Restaurant or pickup location unavailable")
        await record_event(conn, order, "PLACED", actor.id)
        return order

    return await transact(db, place)


@router.get("/{order_id}")
async def read_order(order_id: UUID, actor: CurrentActor, db: Database) -> Order:
    """Read as the customer, owning restaurant, assigned rider or admin."""
    async with db.connect() as conn:
        result = await conn.execute(
            text("""
                SELECT o.id, o.status, o.total, o.payment_status, o.version,
                       o.customer_id, o.restaurant_id, a.rider_id
                FROM orders o LEFT JOIN offers a ON a.order_id = o.id AND a.state = 'ASSIGNED'
                WHERE o.id = :id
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


NEXT = {"PLACED": "ACCEPTED", "ACCEPTED": "READY", "READY": "PICKED_UP", "PICKED_UP": "DELIVERED"}


def authorize_change(
    actor: Actor, row: RowMapping, target: Stage, offer: RowMapping | None
) -> None:
    status = row["status"]
    if target == "CANCELLED":
        if actor.role == Role.CUSTOMER and actor.id == row["customer_id"]:
            allowed = status == "PLACED"
        elif actor.role == Role.ADMIN or (
            actor.role == Role.RESTAURANT and actor.id == row["restaurant_id"]
        ):
            allowed = status in ("PLACED", "ACCEPTED", "READY")
        else:
            raise HTTPException(403, "Access denied")
        if not allowed:
            raise HTTPException(409, "Order can no longer be cancelled")
        return

    if target in ("ACCEPTED", "READY"):
        actor.require_role(Role.RESTAURANT)
        if actor.id != row["restaurant_id"]:
            raise HTTPException(403, "Access denied")
    else:
        actor.require_role(Role.RIDER)
        if offer is None or offer["state"] != "ASSIGNED" or offer["rider_id"] != actor.id:
            raise HTTPException(403, "Access denied")
    if NEXT.get(status) != target or row["payment_status"] != "PAID":
        raise HTTPException(409, "Invalid order transition or payment pending")


async def live_offer(conn: AsyncConnection, order_id: UUID) -> RowMapping | None:
    # A cancellation may have revoked the assignment while we waited for the order lock.
    result = await conn.execute(
        text("""
            SELECT id, rider_id, state FROM offers
            WHERE order_id = :id AND state IN ('PENDING', 'ASSIGNED')
        """),
        {"id": order_id},
    )
    return result.mappings().one_or_none()


async def release_offer(conn: AsyncConnection, offer: RowMapping, target: Stage) -> None:
    await conn.execute(
        text("SELECT id FROM actors WHERE id = :id FOR NO KEY UPDATE"), {"id": offer["rider_id"]}
    )
    released = await conn.scalar(
        text("""
            UPDATE offers SET state = :target, released_at = clock_timestamp()
            WHERE id = :id AND state = :expected RETURNING id
        """),
        {
            "id": offer["id"],
            "expected": offer["state"],
            "target": "COMPLETED" if target == "DELIVERED" else "REVOKED",
        },
    )
    if released is None:
        raise HTTPException(409, "Reservation changed")


@router.post("/{order_id}/status")
async def change_status(
    order_id: UUID, data: StatusChange, actor: CurrentActor, db: Database
) -> Order:
    """Advance one stage or cancel before pickup with a reason."""
    target = data.status

    async def advance(conn: AsyncConnection) -> Order:
        rider_id = actor.id if actor.role == Role.RIDER else None
        row = await lock_order(conn, order_id, rider_id=rider_id)
        offer = None
        if target in ("PICKED_UP", "DELIVERED", "CANCELLED"):
            offer = await live_offer(conn, order_id)
        authorize_change(actor, row, target, offer)
        if offer is not None and target in ("CANCELLED", "DELIVERED"):
            await release_offer(conn, offer, target)

        # The column name comes from the closed Stage enum, never free text.
        stamp = target.lower() + "_at"
        result = await conn.execute(
            text(f"""
                WITH changed AS (
                    UPDATE orders SET status = :status, {stamp} = clock_timestamp(),
                        version = version + 1, cancellation_reason = :reason,
                        needs_reconciliation = (:status = 'CANCELLED' AND payment_status = 'PAID')
                    WHERE id = :id RETURNING id, status, total, payment_status, version
                ), logged AS (
                    INSERT INTO order_events (order_id, version, kind, actor_id)
                    SELECT id, version, status, :actor FROM changed
                ), queued AS (
                    INSERT INTO dispatch_jobs (kind, order_id)
                    SELECT 'match', id FROM changed WHERE status='READY'
                )
                SELECT * FROM changed
            """),
            {"id": order_id, "status": target, "reason": data.reason, "actor": actor.id},
        )
        return Order.model_validate(result.mappings().one())

    return await transact(db, advance)
