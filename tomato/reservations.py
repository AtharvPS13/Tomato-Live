"""Shared slot resolution for the worker and authenticated rider requests."""

from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

PICKUP_RADIUS_M = 3000


class Offer(BaseModel):
    offer_id: UUID
    order_id: UUID


async def resolve(
    conn: AsyncConnection, offer_id: UUID, *, caller: UUID | None = None
) -> Offer | None:
    """Run the same database decision as the API under the worker's transaction."""
    result = await conn.scalar(
        text("SELECT resolve_offer(:id, :caller)"), {"id": offer_id, "caller": caller}
    )
    if result is None or "error" in result:
        return None
    return Offer.model_validate(result)
