"""Authenticated, resumable customer tracking over server-sent events."""

import asyncio
import json
import time
from collections.abc import AsyncGenerator, AsyncIterator
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from sqlalchemy import RowMapping
from sqlalchemy.exc import SQLAlchemyError
from starlette.responses import StreamingResponse
from starlette.types import Message, Send

from tomato.auth import CurrentActor, Role, unauthorized
from tomato.errors import ErrorResponse
from tomato.tracking_hub import TrackingHub

router = APIRouter(
    prefix="/api/orders",
    tags=["Tracking"],
    responses={status: {"model": ErrorResponse} for status in (401, 403, 503)},
)
RECHECK_SECONDS = 3.0
HEARTBEAT_SECONDS = 15.0
TERMINAL = {"DELIVERED", "CANCELLED"}


class EventStream(StreamingResponse):
    media_type = "text/event-stream"

    def __init__(self, content: AsyncIterator[str], expires: int) -> None:
        super().__init__(
            content,
            headers={"Cache-Control": "private, no-store, no-transform", "X-Accel-Buffering": "no"},
        )
        self.expires = expires

    async def stream_response(self, send: Send) -> None:
        async def bounded_send(message: Message) -> None:
            timeout = 5.0
            if message.get("more_body"):
                timeout = min(timeout, self.expires - time.time())
                if timeout <= 0:
                    raise TimeoutError
            async with asyncio.timeout(timeout):
                await send(message)

        try:
            await super().stream_response(bounded_send)
        except TimeoutError:
            # A stalled reader can reconnect with its last durable event ID.
            return


def parse_cursor(value: str | None) -> int | None:
    if value is None:
        return None
    if len(value) <= 19 and value.isascii() and value.isdecimal() and int(value) < 2**63:
        return int(value)
    return -1


def snapshot(row: RowMapping) -> dict[str, Any]:
    reason = None
    if row["status"] in TERMINAL:
        reason = row["status"]
    elif row["status"] == "PLACED":
        reason = "AWAITING_PAYMENT" if row["payment_status"] == "PENDING" else "AWAITING_RESTAURANT"
    elif row["status"] == "ACCEPTED":
        reason = "PREPARING"
    elif not row["assigned"]:
        reason = "SEARCHING_FOR_RIDER"
    elif row["stale"]:
        reason = "STALE_GPS"

    return {
        "order_id": str(row["id"]),
        "status": row["status"],
        "payment_status": row["payment_status"],
        "version": row["version"],
        "assigned": row["assigned"],
        "location": {"lat": row["lat"], "lng": row["lng"]} if row["lat"] is not None else None,
        "location_revision": row["revision"],
        "location_received_at": row["received_at"].isoformat() if row["received_at"] else None,
        "gps_stale": row["stale"],
        "eta_minutes": row["eta_minutes"],
        "eta_reason": reason,
        **({"traffic_adjusted": True} if row.get("traffic_adjusted") else {}),
    }


def event(name: str, data: dict[str, Any], version: int | None = None) -> str:
    prefix = "" if version is None else f"id: {version}\n"
    return f"{prefix}event: {name}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"


def frames(row: RowMapping, cursor: int | None, *, initial: bool) -> str:
    version: int = row["version"]
    events = row["events"] or []
    current = snapshot(row)
    if cursor is None:
        return event("snapshot", current, version)
    if cursor < 0 or version - cursor != len(events):
        return event("reset", current, version)
    # Send the cursor and corresponding state in the same bounded write.
    replay = "".join(event("milestone", item, item["version"]) for item in events)
    return replay + event("snapshot" if initial else "update", current)


async def changes(
    hub: TrackingHub,
    signal: asyncio.Event,
    customer: UUID,
    row: RowMapping,
    cursor: int | None,
    expires: int,
) -> AsyncGenerator[str, None]:
    previous = None
    heartbeat = time.monotonic() + HEARTBEAT_SECONDS
    while time.time() < expires:
        key = (
            row["version"],
            row["revision"],
            row["stale"],
            row["eta_minutes"],
            row.get("traffic_adjusted"),
        )
        if key != previous:
            yield frames(row, cursor, initial=previous is None)
            if row["status"] in TERMINAL:
                return
            cursor = row["version"]
            previous = key
            heartbeat = time.monotonic() + HEARTBEAT_SECONDS
        elif time.monotonic() >= heartbeat:
            yield ": keep-alive\n\n"
            heartbeat = time.monotonic() + HEARTBEAT_SECONDS

        try:
            await asyncio.wait_for(signal.wait(), min(RECHECK_SECONDS, expires - time.time()))
        except TimeoutError:
            pass
        if time.time() >= expires:
            return
        # Clear before the query so a commit during the read wakes us again.
        signal.clear()
        try:
            # A subscriber's deadline is independent of the shared batch.
            async with asyncio.timeout(expires - time.time()):
                # Keep the last delivered cursor across transient failures.
                # A revoked account returns None and closes without any retry.
                for delay in (0, 0.1, 0.25):
                    if delay:
                        await asyncio.sleep(delay)
                    try:
                        refreshed = await hub.read(row["id"], customer, cursor)
                        break
                    except SQLAlchemyError:
                        continue
                else:
                    return
        except TimeoutError:
            return
        if refreshed is None:
            return
        row = refreshed


async def watch(
    order_id: UUID, request: Request, actor: CurrentActor
) -> AsyncIterator[asyncio.Event]:
    actor.require_role(Role.CUSTOMER)
    hub: TrackingHub = request.app.state.tracking
    async with hub.subscribe(order_id) as signal:
        yield signal


@router.get(
    "/{order_id}/track",
    status_code=200,
    response_class=EventStream,
    responses={200: {"content": {"text/event-stream": {"schema": {"type": "string"}}}}},
)
async def track(
    order_id: UUID,
    request: Request,
    actor: CurrentActor,
    signal: Annotated[asyncio.Event, Depends(watch)],
    last_event_id: Annotated[str | None, Header()] = None,
) -> EventStream:
    """Stream an owned order using a bearer token and optional Last-Event-ID.

    A snapshot includes status, payment_status, version, assigned, location,
    location_revision, location_received_at, gps_stale, eta_minutes and eta_reason.
    Reconnect with the last numeric ID to replay missed milestones before the
    snapshot. An invalid or unavailable cursor produces a reset. GPS updates
    have no new event ID. The stream ends on delivery, cancellation or expiry.
    """
    hub: TrackingHub = request.app.state.tracking
    cursor = parse_cursor(last_event_id)
    expires: int = request.state.token_expiry
    try:
        async with asyncio.timeout(expires - time.time()):
            row = await hub.read(order_id, actor.id, cursor)
    except TimeoutError as exc:
        raise unauthorized() from exc
    if row is None:
        raise HTTPException(403, "Access denied")
    if time.time() >= expires:
        raise unauthorized()
    return EventStream(changes(hub, signal, actor.id, row, cursor, expires), expires)
