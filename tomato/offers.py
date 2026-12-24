"""Resolve an exact pending reservation under the order, rider and offer locks."""

from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel

from tomato.auth import Commands, TokenClaims, unauthorized
from tomato.errors import ErrorResponse
from tomato.orders import retry_aborted
from tomato.reservations import Offer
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
    rider_id: UUID, actor: TokenClaims, db: Commands, request: Request, response: Response
) -> Pending:
    """List only the signed-in rider's current, actionable offers."""
    check_rider(rider_id, actor)
    response.headers["Cache-Control"] = "no-store"
    records = await db.query(
        """
            SELECT f.id AS offer_id, f.order_id FROM actors a
            LEFT JOIN rider_locations l ON l.rider_id=a.id
                AND l.received_at > clock_timestamp() - interval '60 seconds'
            LEFT JOIN offers f ON f.rider_id=l.rider_id AND f.state='PENDING'
                AND f.expires_at > clock_timestamp()
            WHERE a.id=%(rider)s AND a.role='rider' AND a.enabled
                AND (NOT a.is_eval OR %(enable_eval)s)
            ORDER BY f.expires_at, f.id
        """,
        {"rider": rider_id, "enable_eval": request.app.state.enable_eval},
    )
    if not records:
        raise unauthorized()
    return Pending(offers=[Offer.model_validate(row) for row in records if row["offer_id"]])


@router.post("/{offer_id}/accept")
async def accept(
    offer_id: UUID, rider_id: UUID, actor: TokenClaims, db: Commands, request: Request
) -> Offer:
    """Accept once. Replays of a live assignment return the same reservation."""

    check_rider(rider_id, actor)

    async def claim() -> Offer:
        records = await db.query(
            """
            SELECT resolve_offer(%(offer)s, id) AS receipt
            FROM actors WHERE id=%(rider)s AND role='rider' AND enabled
                AND (NOT is_eval OR %(enable_eval)s)
            """,
            {"offer": offer_id, "rider": rider_id, "enable_eval": request.app.state.enable_eval},
        )
        if not records:
            raise unauthorized()
        result = records[0]["receipt"]
        # Expiry can release a stale offer. Commit the statement before 409.
        if result is None:
            raise HTTPException(409, "Offer no longer available")
        if "error" in result:
            raise HTTPException(403, "Access denied")
        return Offer.model_validate(result)

    return await retry_aborted(claim)
