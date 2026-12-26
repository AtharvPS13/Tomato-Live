"""Receive signed payment confirmations without trusting caller-supplied order state."""

import hashlib
import hmac
import re
import time
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel, Field, SecretStr, ValidationError

from tomato.auth import Commands, CurrentActor, Role
from tomato.commands import CommandPool
from tomato.errors import ErrorResponse
from tomato.orders import Amount, Order, retry_aborted

router = APIRouter(
    tags=["Payments"],
    responses={status: {"model": ErrorResponse} for status in (400, 401, 404, 409, 413, 503)},
)
MAX_WEBHOOK_BYTES = 64 * 1024
SIGNATURE = re.compile(r"t=([0-9]{1,12}),[ \t]*v1=([a-fA-F0-9]{64})")


class PaymentData(BaseModel):
    order_id: UUID
    amount: Amount


class PaymentEvent(BaseModel):
    id: str = Field(pattern=r"^[!-~]{1,255}$")
    type: Literal["payment.succeeded"]
    data: PaymentData


def check_timestamp(timestamp: str, tolerance: int) -> None:
    if abs(int(time.time()) - int(timestamp)) > tolerance:
        raise HTTPException(401, "Payment timestamp outside allowed window")


async def read_verified_body(
    request: Request,
    header: str,
    secret: SecretStr,
    tolerance: int,
    evaluation_key: SecretStr | None,
) -> tuple[bytearray, bool | None]:
    match = SIGNATURE.fullmatch(header)
    if not match:
        raise HTTPException(401, "Invalid payment signature")
    timestamp, signature = match.groups()
    check_timestamp(timestamp, tolerance)
    try:
        length = int(request.headers.get("content-length", "0"))
    except ValueError:
        raise HTTPException(400, "Invalid Content-Length") from None
    if length < 0:
        raise HTTPException(400, "Invalid Content-Length")
    if length > MAX_WEBHOOK_BYTES:
        raise HTTPException(413, "Payment payload too large")

    prefix = timestamp.encode("ascii") + b"."
    mac = hmac.new(secret.get_secret_value().encode(), prefix, "sha256")
    eval_mac = (
        hmac.new(evaluation_key.get_secret_value().encode(), prefix, "sha256")
        if evaluation_key
        else None
    )
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > MAX_WEBHOOK_BYTES:
            raise HTTPException(413, "Payment payload too large")
        raw.extend(chunk)
        mac.update(chunk)
        if eval_mac:
            eval_mac.update(chunk)

    # A slow upload can outlive the timestamp window.
    check_timestamp(timestamp, tolerance)
    supplied = bytes.fromhex(signature)
    regular = hmac.compare_digest(mac.digest(), supplied)
    evaluation = hmac.compare_digest(eval_mac.digest(), supplied) if eval_mac else None
    if not regular and not evaluation:
        raise HTTPException(401, "Invalid payment signature")
    return raw, evaluation


# Both paths serialize against the same order lock, uniqueness constraints and milestone.
RECORD = """
        ), receipt AS (
            INSERT INTO payment_events (event_id, order_id, amount, body_digest, outcome)
            SELECT %(event)s, id, total, %(digest)s,
                   CASE WHEN status='CANCELLED' THEN 'RECONCILE' ELSE 'APPLIED' END
            FROM target WHERE payment_status='PENDING' AND payable
            ON CONFLICT DO NOTHING RETURNING order_id, outcome
        ), changed AS (
            UPDATE orders SET payment_status='PAID', needs_reconciliation=(outcome='RECONCILE'),
                version=version+1
            FROM receipt WHERE id=receipt.order_id
            RETURNING id, status, total, payment_status, version
        ), logged AS (
            INSERT INTO order_events (order_id, version, kind)
            SELECT id, version, 'PAYMENT_SUCCEEDED' FROM changed
        )
        SELECT target.payment_status AS previous, target.total AS expected, changed.*
        FROM target LEFT JOIN changed USING (id)
"""


async def apply_payment(
    db: CommandPool, event: PaymentEvent, digest: bytes, evaluation: bool | None
) -> Order:
    # A space cannot appear in a provider event ID. Isolate replay keys from
    # both ordinary payments and the reserved demo checkout namespace.
    event_id = f"eval {event.id}" if evaluation else event.id
    records = await db.query(
        """
        WITH target AS MATERIALIZED (
            SELECT o.id, o.status, o.total, o.payment_status, o.total=%(amount)s AS payable
            FROM orders o JOIN actors c ON c.id=o.customer_id
            JOIN actors r ON r.id=o.restaurant_id
            WHERE o.id=%(order)s AND (CAST(%(evaluation)s AS boolean) IS NULL
                OR (c.is_eval=%(evaluation)s AND r.is_eval=%(evaluation)s))
            FOR UPDATE OF o
        """
        + RECORD,
        {
            "event": event_id,
            "evaluation": evaluation,
            "order": event.data.order_id,
            "amount": event.data.amount,
            "digest": digest,
        },
    )
    if not records:
        raise HTTPException(404, "Order not found")
    row = records[0]
    if row["previous"] != "PENDING":
        raise HTTPException(409, "Payment already recorded")
    if row["expected"] != event.data.amount:
        raise HTTPException(409, "Payment amount does not match order total")
    if row["id"] is None:
        raise HTTPException(409, "Payment event already recorded")
    return Order.model_validate(row)


@router.post("/api/orders/{order_id}/demo-payment", responses={403: {"model": ErrorResponse}})
async def demo_payment(
    order_id: UUID, actor: CurrentActor, db: Commands, request: Request
) -> Order:
    """Confirm a synthetic checkout. Only the demo customer can pay its own open menu order."""
    if not request.app.state.enable_demo_store:
        raise HTTPException(404, "Demo payments disabled")
    actor.require_role(Role.CUSTOMER)
    event_id = f"demo:{order_id}"

    async def confirm() -> Order:
        rows = await db.query(
            """
            WITH target AS MATERIALIZED (
                SELECT o.id, o.status, o.total, o.payment_status, o.status='PLACED' AS payable
                FROM orders o JOIN actors c ON c.id=o.customer_id
                JOIN actors r ON r.id=o.restaurant_id
                WHERE o.id=%(order)s AND o.customer_id=%(customer)s AND o.basket IS NOT NULL
                    AND c.is_demo AND r.is_demo AND c.enabled AND r.enabled
                FOR UPDATE OF o
            """
            + RECORD,
            {
                "order": order_id,
                "customer": actor.id,
                "event": event_id,
                "digest": hashlib.sha256(event_id.encode()).digest(),
            },
        )
        if not rows:
            raise HTTPException(404, "Demo order unavailable")
        if rows[0]["id"] is None:
            raise HTTPException(409, "Order no longer awaiting payment")
        return Order.model_validate(rows[0])

    return await retry_aborted(confirm)


@router.post(
    "/api/payments/webhook",
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "example": {
                        "id": "evt_1",
                        "type": "payment.succeeded",
                        "data": {
                            "order_id": "9b068e53-3a38-4898-a796-11ef6dbfedc6",
                            "amount": 12900,
                        },
                    }
                }
            },
        },
    },
)
async def webhook(
    request: Request,
    db: Commands,
    x_signature: Annotated[
        str | None, Header(description="t=<Unix seconds>,v1=<HMAC-SHA256 hex>")
    ] = None,
) -> Order:
    """Verify the timestamp, a literal dot and the exact request bytes. Replays return 409."""
    secret: SecretStr | None = request.app.state.webhook_secret
    if secret is None or not secret.get_secret_value().strip():
        raise HTTPException(503, "Payment verification is not configured")
    if not x_signature or len(request.headers.getlist("x-signature")) != 1:
        raise HTTPException(401, "Supply one payment signature")
    raw, evaluation = await read_verified_body(
        request,
        x_signature,
        secret,
        request.app.state.webhook_tolerance_seconds,
        request.app.state.eval_webhook_secret,
    )
    try:
        event = PaymentEvent.model_validate_json(raw)
    except ValidationError:
        raise HTTPException(422, "Invalid payment event") from None
    digest = hashlib.sha256(raw).digest()
    return await retry_aborted(lambda: apply_payment(db, event, digest, evaluation))
