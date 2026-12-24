"""Receive signed payment confirmations without trusting caller-supplied order state."""

import hashlib
import hmac
import re
import time
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel, Field, SecretStr, ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from tomato.auth import Database
from tomato.errors import ErrorResponse
from tomato.orders import Amount, Order, lock_order, transact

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
    request: Request, header: str, secret: SecretStr, tolerance: int
) -> bytearray:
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

    mac = hmac.new(secret.get_secret_value().encode(), timestamp.encode("ascii") + b".", "sha256")
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > MAX_WEBHOOK_BYTES:
            raise HTTPException(413, "Payment payload too large")
        raw.extend(chunk)
        mac.update(chunk)

    # A slow upload can outlive the timestamp window.
    check_timestamp(timestamp, tolerance)
    if not hmac.compare_digest(mac.digest(), bytes.fromhex(signature)):
        raise HTTPException(401, "Invalid payment signature")
    return raw


async def apply_payment(conn: AsyncConnection, event: PaymentEvent, digest: bytes) -> Order:
    data = event.data
    row = await lock_order(conn, data.order_id)
    if row["payment_status"] != "PENDING":
        raise HTTPException(409, "Payment already recorded")
    if data.amount != row["total"]:
        raise HTTPException(409, "Payment amount does not match order total")

    late = row["status"] == "CANCELLED"
    # Only the transaction that wins both payment uniqueness checks can
    # update the order and append its milestone. Never reopen a late payment.
    result = await conn.execute(
        text("""
            WITH receipt AS (
                INSERT INTO payment_events (event_id, order_id, amount, body_digest, outcome)
                VALUES (:event, :order, :amount, :digest, :outcome)
                ON CONFLICT DO NOTHING RETURNING order_id
            ), changed AS (
                UPDATE orders SET payment_status='PAID', needs_reconciliation=:late,
                    version=version+1
                FROM receipt WHERE id=receipt.order_id
                RETURNING id, status, total, payment_status, version
            ), logged AS (
                INSERT INTO order_events (order_id, version, kind)
                SELECT id, version, 'PAYMENT_SUCCEEDED' FROM changed
            )
            SELECT * FROM changed
        """),
        {
            "event": event.id,
            "order": data.order_id,
            "amount": data.amount,
            "digest": digest,
            "outcome": "RECONCILE" if late else "APPLIED",
            "late": late,
        },
    )
    changed = result.mappings().one_or_none()
    if changed is None:
        raise HTTPException(409, "Payment event already recorded")
    return Order.model_validate(changed)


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
    db: Database,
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
    raw = await read_verified_body(
        request, x_signature, secret, request.app.state.webhook_tolerance_seconds
    )
    try:
        event = PaymentEvent.model_validate_json(raw)
    except ValidationError:
        raise HTTPException(422, "Invalid payment event") from None
    digest = hashlib.sha256(raw).digest()
    return await transact(db, lambda conn: apply_payment(conn, event, digest), actor=None)
