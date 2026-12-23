"""Read-only two-drop guidance. No route or reservation is written on a read."""

from uuid import UUID

from fastapi import APIRouter, Response
from pydantic import BaseModel
from sqlalchemy import text

from tomato.auth import Database
from tomato.errors import ErrorResponse
from tomato.evaluation import Point
from tomato.riders import OwnRider

router = APIRouter(
    prefix="/api/riders/{rider_id}",
    tags=["Riders"],
    responses={s: {"model": ErrorResponse} for s in (401, 403, 503)},
)


class Stop(BaseModel):
    order_id: UUID
    delivery: Point
    added_minutes: float


class Route(BaseModel):
    pickup: Point | None = None
    stops: list[Stop]
    outbound_metres: float = 0
    saved_metres: float = 0


# Compare both permutations without rounding. Only the second customer incurs
# a detour. Stop order uses fixed 20 km/h travel, independent of GPS jitter.
CHOOSE = """
    SELECT p.*, d.gap, p.direct + d.gap AS metres,
           p.other - d.gap AS saved, cost.extra
    FROM distances d
    CROSS JOIN LATERAL (VALUES
        (d.a, d.b, d.da, d.db),
        (d.b, d.a, d.db, d.da)
    ) AS p(first_id, second_id, direct, other)
    CROSS JOIN LATERAL (
        SELECT 1 + greatest(0, p.direct - p.other + d.gap) * (1.25 * 60 / 20000) AS extra
    ) cost
    WHERE d.da + d.db > 0 AND p.other - d.gap >= (d.da + d.db) * 0.10
      AND cost.extra <= 3
    ORDER BY metres, cost.extra, p.first_id LIMIT 1
"""


def plan_sql(rider: str) -> str:
    """Internal SQL expression only. The HTTP rider ID is always a bind parameter."""
    return f"""
        WITH active AS MATERIALIZED (
            SELECT o.id, o.restaurant_id, o.pickup, o.dropoff, o.picked_up_at, f.accepted_at
            FROM offers f JOIN orders o ON o.id=f.order_id
            WHERE f.rider_id={rider} AND f.state='ASSIGNED'
              AND o.status IN ('READY','PICKED_UP')
            LIMIT 3
        ), distances AS MATERIALIZED (
            SELECT a.id AS a, b.id AS b, ST_Distance(a.pickup,a.dropoff,false) AS da,
                   ST_Distance(a.pickup,b.dropoff,false) AS db,
                   ST_Distance(a.dropoff,b.dropoff,false) AS gap
            FROM active a JOIN active b ON a.id<b.id AND a.restaurant_id=b.restaurant_id
            WHERE (SELECT count(*) FROM active)=2
              AND ST_Equals(a.pickup::geometry,b.pickup::geometry)
              AND a.accepted_at IS NOT NULL AND b.accepted_at IS NOT NULL
              AND greatest(a.accepted_at,b.accepted_at) <
                  coalesce(least(a.picked_up_at,b.picked_up_at),'infinity'::timestamptz)
        ), choice AS ({CHOOSE})
        SELECT c.*, a.pickup, a.dropoff AS first_pin, b.dropoff AS second_pin,
               a.picked_up_at IS NULL OR b.picked_up_at IS NULL AS needs_pickup
        FROM choice c JOIN active a ON a.id=c.first_id JOIN active b ON b.id=c.second_id
    """


# Keep the original view and its query plan when disabled. The optional
# lateral read shares the snapshot of the tracking batch or support read.
# Only the customer's own scalar ETA leaves this join.
def tracking_eta(alias: str, enabled: bool) -> tuple[str, str]:
    if not enabled:
        return f"{alias}.eta_minutes", ""
    join = f"""
        LEFT JOIN LATERAL (
            SELECT CASE WHEN {alias}.id=p.first_id THEN
                travel_minutes(p.pickup,p.first_pin,l.position,NOT p.needs_pickup,l.speed_kmh)
            ELSE ceil(1 + CASE WHEN p.needs_pickup THEN 2 ELSE 0 END +
                (p.gap + CASE WHEN p.needs_pickup
                     THEN ST_Distance(l.position,p.pickup,false) + p.direct
                     ELSE ST_Distance(l.position,p.first_pin,false) END)
                * 1.25 * 60 / (1000 * coalesce(l.speed_kmh,20)))::integer
            END AS minutes
            FROM ({plan_sql(f"{alias}.rider_id")}) p
            JOIN rider_locations l ON l.rider_id={alias}.rider_id
            WHERE {alias}.rider_id IS NOT NULL AND NOT {alias}.stale
              AND {alias}.id IN (p.first_id,p.second_id)
        ) route ON true
    """
    return f"coalesce(route.minutes, {alias}.eta_minutes) AS eta_minutes", join


READ_ROUTE = text(f"""
    SELECT first_id, second_id, metres, saved, extra, needs_pickup,
           ST_Y(pickup::geometry) AS lat, ST_X(pickup::geometry) AS lng,
           ST_Y(first_pin::geometry) AS lat1, ST_X(first_pin::geometry) AS lng1,
           ST_Y(second_pin::geometry) AS lat2, ST_X(second_pin::geometry) AS lng2
    FROM ({plan_sql(":rider")}) plan
""")


@router.get("/route")
async def route(rider: OwnRider, db: Database, response: Response) -> Route:
    """Return the owner's suggested two-drop route, or empty stops for independent orders."""
    response.headers["Cache-Control"] = "private, no-store"
    async with db.connect() as conn:
        row = (await conn.execute(READ_ROUTE, {"rider": rider})).one_or_none()
    if row is None:
        return Route(stops=[])
    return Route(
        pickup=Point(lat=row.lat, lng=row.lng) if row.needs_pickup else None,
        stops=[
            Stop(
                order_id=row.first_id, delivery=Point(lat=row.lat1, lng=row.lng1), added_minutes=0
            ),
            Stop(
                order_id=row.second_id,
                delivery=Point(lat=row.lat2, lng=row.lng2),
                added_minutes=row.extra,
            ),
        ],
        outbound_metres=row.metres,
        saved_metres=row.saved,
    )
