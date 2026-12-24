"""Resolve an exact pending reservation under the order, rider and offer locks."""

from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from tomato.auth import Database, TokenClaims, unauthorized
from tomato.errors import ErrorResponse
from tomato.orders import transact
from tomato.reservations import Offer, OfferAccessDenied
from tomato.reservations import resolve as resolve
from tomato.riders import check_rider

router = APIRouter(
    prefix="/api/riders/{rider_id}/offers",
    tags=["Riders"],
    responses={status: {"model": ErrorResponse} for status in (401, 403, 409, 503)},
)


class Pending(BaseModel):
    offers: list[Offer]


@router.get("")
async def pending(
    rider_id: UUID, actor: TokenClaims, db: Database, request: Request, response: Response
) -> Pending:
    """List only the signed-in rider's current, actionable offers."""
    check_rider(rider_id, actor)
    response.headers["Cache-Control"] = "no-store"
    async with db.connect() as conn:
        rows = await conn.execute(
            text("""
                SELECT f.id AS offer_id, f.order_id FROM actors a
                LEFT JOIN rider_locations l ON l.rider_id=a.id
                    AND l.received_at > clock_timestamp() - interval '60 seconds'
                LEFT JOIN offers f ON f.rider_id=l.rider_id AND f.state='PENDING'
                    AND f.expires_at > clock_timestamp()
                WHERE a.id=:rider AND a.role='rider' AND a.enabled
                    AND (NOT a.is_eval OR :enable_eval)
                ORDER BY f.expires_at, f.id
            """),
            {"rider": rider_id, "enable_eval": request.app.state.enable_eval},
        )
    records = rows.mappings().all()
    if not records:
        raise unauthorized()
    return Pending(offers=[Offer.model_validate(row) for row in records if row["offer_id"]])


@router.post("/{offer_id}/accept")
async def accept(
    offer_id: UUID, rider_id: UUID, actor: TokenClaims, db: Database, request: Request
) -> Offer:
    """Accept once. Replays of a live assignment return the same reservation."""

    async def claim(conn: AsyncConnection) -> Offer | None:
        check_rider(rider_id, actor)
        return await resolve(conn, offer_id, caller=rider_id)

    try:
        result = await transact(db, claim, actor=actor, enable_eval=request.app.state.enable_eval)
    except OfferAccessDenied:
        raise HTTPException(403, "Access denied") from None
    # A late acceptance may itself have released a stale offer. Commit it before 409.
    if result is None:
        raise HTTPException(409, "Offer no longer available")
    return result
