"""Customer-only, read-only support for a single server-bound order."""

import asyncio
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from prometheus_client import Counter
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import RowMapping, text
from sqlalchemy.exc import SQLAlchemyError

from tomato.auth import Database, Role, TokenClaims, unauthorized
from tomato.errors import ErrorResponse
from tomato.orders import Stage
from tomato.routes import tracking_eta
from tomato.support_model import QUESTIONS, Gemini, InvalidReply

router = APIRouter(
    prefix="/api/support",
    tags=["Support"],
    responses={status: {"model": ErrorResponse} for status in (401, 403, 429, 503)},
)
MODEL_SECONDS = 3.0
FALLBACK = Counter("support_fallback", "Local support answers by fallback reason", ["reason"])
COMPLETED = Counter("support_model_success", "Validated support exchanges", ["tool"])
DELAYS = Counter("support_delay", "Support observations by evidence code", ["code"])
Code = Literal["UNKNOWN", "NO_ELIGIBLE_RIDER", "OFFER_TIMEOUT", "LOCATION_STALE"]


class Question(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    order_id: UUID
    question: str = Field(min_length=1, max_length=200, examples=list(QUESTIONS.values()))


class Answer(BaseModel):
    answer: str
    status: Stage
    eta_minutes: int | None
    gps_stale: bool
    delay_code: Code
    delay_confirmed: bool | None
    at_risk: bool


class Snapshot(BaseModel):
    status: Stage
    payment_status: str
    assigned: bool
    eta_minutes: int | None
    gps_stale: bool
    version: int
    stage_seconds: int | None


class Evidence(BaseModel):
    delay_code: Code
    delay_confirmed: bool | None
    at_risk: bool
    expired_offers: int
    target: datetime | None
    observed_at: datetime


def get_order_snapshot(row: RowMapping) -> Snapshot:
    stage_start = row[row["status"].lower() + "_at"]
    return Snapshot(
        status=row["status"],
        payment_status=row["payment_status"],
        assigned=row["assigned"],
        eta_minutes=row["eta_minutes"],
        gps_stale=row["stale"],
        version=row["version"],
        stage_seconds=max(0, int((row["now"] - stage_start).total_seconds()))
        if stage_start
        else None,
    )


def explain_delay(row: RowMapping) -> Evidence:
    target = row["initial_eta_at"]
    observed = row["delivered_at"] or row["now"]
    confirmed = None
    risk = False
    code: Code = "UNKNOWN"
    if row["status"] == "READY" and not row["assigned"]:
        if row["wait_reason"] == "NO_SUPPLY":
            code = "NO_ELIGIBLE_RIDER"
        elif row["expired"]:
            code = "OFFER_TIMEOUT"
    elif row["assigned"] or row["status"] == "DELIVERED":
        if row["stale"]:
            code = "LOCATION_STALE"
        if target and (observed > target or row["delivered_at"] or not row["stale"]):
            confirmed = observed > target
            # A rounded-up minute alone cannot establish that the forecast slipped.
            if not confirmed and row["eta_minutes"] is not None:
                risk = observed + timedelta(minutes=row["eta_minutes"] - 1) >= target
    return Evidence(
        delay_code=code,
        delay_confirmed=confirmed,
        at_risk=risk,
        expired_offers=row["expired"],
        target=target,
        observed_at=observed,
    )


def render(row: RowMapping, tool: str, eta_first: bool) -> Answer:
    state = get_order_snapshot(row)
    evidence = explain_delay(row)
    stage = {
        "PLACED": (
            "Your order is awaiting payment."
            if state.payment_status == "PENDING"
            else "Your paid order is waiting for the restaurant to accept it."
        ),
        "ACCEPTED": "The restaurant is preparing your order.",
        "READY": (
            "Your order is ready and a rider is assigned."
            if state.assigned
            else "Your order is ready and we are looking for a rider."
        ),
        "PICKED_UP": "The rider has picked up your order.",
        "CANCELLED": "Your order was cancelled.",
        "DELIVERED": "Your order was delivered.",
    }[state.status]
    lines = [stage]
    if state.eta_minutes is not None:
        unit = "minute" if state.eta_minutes == 1 else "minutes"
        lines.insert(0 if eta_first else 1, f"Estimated arrival in {state.eta_minutes} {unit}.")
    elif state.gps_stale:
        lines.append("The rider's location is out of date, so there is no current ETA.")
    elif state.status not in ("CANCELLED", "DELIVERED"):
        lines.append("There is no delivery estimate yet.")

    if tool == "explain_delay" and state.status != "CANCELLED":
        if evidence.delay_code == "NO_ELIGIBLE_RIDER":
            lines.append("The last search found no eligible rider.")
        if evidence.expired_offers and state.status != "DELIVERED":
            lines.append("An earlier offer expired before acceptance.")
        if evidence.delay_confirmed:
            lines.append("The original delivery estimate was missed. I can't confirm the cause.")
        elif evidence.at_risk:
            lines.append("The estimate is at risk, but the original delivery time hasn't passed.")
        elif state.status == "DELIVERED" and evidence.delay_confirmed is False:
            lines.append("It arrived within the original estimate.")
        else:
            lines.append("I can't confirm a delay.")
    DELAYS.labels(evidence.delay_code).inc()
    return Answer(
        answer=" ".join(lines),
        status=state.status,
        eta_minutes=state.eta_minutes,
        gps_stale=state.gps_stale,
        delay_code=evidence.delay_code,
        delay_confirmed=evidence.delay_confirmed,
        at_risk=evidence.at_risk,
    )


READ_SQL = """
    SELECT snapshot.*
    FROM actors a
    LEFT JOIN LATERAL (
        SELECT t.status, t.payment_status, t.version, t.placed_at, t.accepted_at, t.ready_at,
               t.picked_up_at, t.delivered_at, t.cancelled_at, t.initial_eta_at,
               t.rider_id IS NOT NULL AS assigned, t.stale, {eta},
               statement_timestamp() AS now, j.wait_reason,
               (SELECT count(*) FROM offers f
                WHERE f.order_id=t.id AND f.state='EXPIRED') AS expired
        FROM order_tracking t
        LEFT JOIN dispatch_jobs j ON j.order_id=t.id AND j.kind='match' AND j.failed_at IS NULL
        {route}
        WHERE t.id=:order AND t.customer_id=a.id AND a.role='customer'
    ) snapshot ON true
    WHERE a.id=:actor AND a.role=:role AND a.enabled AND (NOT a.is_eval OR :enable_eval)
"""
READ = text(READ_SQL.format(eta="t.eta_minutes", route=""))
_route_eta, _route_join = tracking_eta("t", True)
ROUTE_READ = text(READ_SQL.format(eta=_route_eta, route=_route_join))
_traffic_eta, _traffic_join = tracking_eta("t", False, traffic=True)
TRAFFIC_READ = text(READ_SQL.format(eta=_traffic_eta, route=_traffic_join))
_combined_eta, _combined_join = tracking_eta("t", True, traffic=True)
COMBINED_READ = text(READ_SQL.format(eta=_combined_eta, route=_combined_join))


async def consult(model: Gemini, tool: str, read: Callable[[], Awaitable[RowMapping]]) -> bool:
    question = QUESTIONS[tool]
    selection = await model.select(question)
    if not selection.parts or len(selection.parts) != 1:
        raise InvalidReply
    call = selection.parts[0].function_call
    if not call or call.name != tool or call.args or call.partial_args or call.will_continue:
        raise InvalidReply
    row = await read()
    result = get_order_snapshot(row).model_dump()
    if call.name == "explain_delay":
        result.update(explain_delay(row).model_dump(exclude={"target", "observed_at"}))
    return await model.finish(question, selection, result)


@router.post("/ask")
async def ask(
    data: Question, actor: TokenClaims, db: Database, request: Request, response: Response
) -> Answer:
    """Ask “Where is my order?” or “Why is it late?” for your own order.

    Questions are case insensitive with optional trailing punctuation. A null
    delay_confirmed means lateness could not be determined. Stale GPS hides ETA.
    """
    response.headers["Cache-Control"] = "private, no-store"
    expires: int = request.state.token_expiry

    async def read(*, initial: bool = False) -> RowMapping:
        if time.time() >= expires:
            raise unauthorized()
        async with db.connect() as conn:
            result = await conn.execute(
                (
                    (COMBINED_READ if request.app.state.enable_route_batching else TRAFFIC_READ)
                    if request.app.state.enable_fleet_traffic
                    else (ROUTE_READ if request.app.state.enable_route_batching else READ)
                ),
                {
                    "actor": actor.id,
                    "role": actor.role.value,
                    "order": data.order_id,
                    "enable_eval": request.app.state.enable_eval,
                },
            )
            row = result.mappings().one_or_none()
        if time.time() >= expires:
            raise unauthorized()
        if initial and row is None:
            raise unauthorized()
        actor.require_role(Role.CUSTOMER)
        if row is None or row["status"] is None:
            raise HTTPException(403, "Access denied")
        return row

    row = await read(initial=True)
    normalized = " ".join(data.question.casefold().rstrip("?.!").split())
    tool = next((k for k, q in QUESTIONS.items() if q[:-1].casefold() == normalized), None)
    if not tool:
        raise HTTPException(422, "Ask about order location or delay")
    if limits := request.app.state.support_limits:
        limits.charge(str(actor.id))
    model: Gemini | None = request.app.state.support_model
    slots: asyncio.Semaphore = request.app.state.support_slots
    eta_first = False
    if not model or slots.locked():
        FALLBACK.labels("unconfigured" if not model else "busy").inc()
    else:
        async with slots:
            try:
                async with asyncio.timeout(min(MODEL_SECONDS, expires - time.time())):
                    eta_first = await consult(model, tool, read)
                COMPLETED.labels(tool).inc()
            except (HTTPException, SQLAlchemyError):
                raise
            except InvalidReply:
                FALLBACK.labels("invalid").inc()
            except TimeoutError:
                FALLBACK.labels("timeout").inc()
            except Exception:
                FALLBACK.labels("provider").inc()
        # Even an unchanged order version can have different GPS, supply or permissions.
        row = await read()
    return render(row, tool, eta_first)
