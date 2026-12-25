"""Read-only two-drop guidance. No route or reservation is written on a read."""

from uuid import UUID

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel

from tomato.auth import Commands, TokenClaims, unauthorized
from tomato.errors import ErrorResponse
from tomato.evaluation import Point
from tomato.riders import check_rider

router = APIRouter(
    prefix="/api/riders/{rider_id}",
    tags=["Riders"],
    responses={s: {"model": ErrorResponse} for s in (401, 403, 503)},
)


class Stop(BaseModel):
    order_id: UUID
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
def tracking_eta(alias: str, enabled: bool, traffic: bool = False) -> tuple[str, str]:
    base = f"{alias}.eta_minutes"
    target = "CASE WHEN o.status='PICKED_UP' THEN o.dropoff ELSE o.pickup END"
    join = ""
    if enabled:
        base = f"coalesce(route.minutes, {base})"
        target = f"coalesce(route.next_pin, {target})"
        join = f"""
        LEFT JOIN LATERAL (
            SELECT CASE WHEN {alias}.id=p.first_id THEN
                travel_minutes(p.pickup,p.first_pin,l.position,NOT p.needs_pickup,l.speed_kmh)
            ELSE ceil(1 + CASE WHEN p.needs_pickup THEN 2 ELSE 0 END +
                (p.gap + CASE WHEN p.needs_pickup
                     THEN ST_Distance(l.position,p.pickup,false) + p.direct
                     ELSE ST_Distance(l.position,p.first_pin,false) END)
                * 1.25 * 60 / (1000 * coalesce(l.speed_kmh,20)))::integer
            END AS minutes, CASE WHEN p.needs_pickup THEN p.pickup ELSE p.first_pin END AS next_pin
            FROM ({plan_sql(f"{alias}.rider_id")}) p
            JOIN rider_locations l ON l.rider_id={alias}.rider_id
            WHERE {alias}.rider_id IS NOT NULL AND NOT {alias}.stale
              AND {alias}.id IN (p.first_id,p.second_id)
        ) route ON true
    """
    if not traffic:
        return f"{base} AS eta_minutes", join

    # Adjust only the approach to the next stop. Keep the route's detour,
    # handoff and remaining legs, and never count a rider's own slowdown twice.
    join += f"""
        LEFT JOIN LATERAL (
            SELECT round((
                fleet_seconds(d.metres,l.speed_kmh,c.kmh)
                - d.metres * 4.5 / coalesce(l.speed_kmh,20)
            ) / 60)::integer AS extra
            FROM orders o JOIN rider_locations l ON l.rider_id={alias}.rider_id
            CROSS JOIN LATERAL fleet_cells(
                l.position,0,l.rider_id,statement_timestamp()
            ) c
            CROSS JOIN LATERAL (
                SELECT ST_Distance(l.position,{target},false) AS metres
            ) d
            WHERE o.id={alias}.id AND NOT {alias}.stale
              AND c.cell=ST_GeoHash(l.position::geometry,6)
        ) traffic ON true
    """
    return (
        f"{base} + coalesce(traffic.extra,0) AS eta_minutes, "
        "coalesce(traffic.extra>0,false) AS traffic_adjusted",
        join,
    )


READ_ROUTE = f"""
    SELECT plan.first_id, plan.second_id, plan.metres, plan.saved, plan.extra, plan.needs_pickup,
           ST_Y(plan.pickup::geometry) AS lat, ST_X(plan.pickup::geometry) AS lng
    FROM actors owner
    LEFT JOIN LATERAL ({plan_sql("owner.id")}) plan ON true
    WHERE owner.id=%(rider)s AND owner.role='rider' AND owner.enabled
      AND (NOT owner.is_eval OR %(enable_eval)s)
"""


@router.get("/route")
async def route(
    rider_id: UUID, actor: TokenClaims, db: Commands, request: Request, response: Response
) -> Route:
    """Return the owner's suggested two-drop route, or empty stops for independent orders."""
    check_rider(rider_id, actor)
    response.headers["Cache-Control"] = "private, no-store"
    rows = await db.query(
        READ_ROUTE, {"rider": rider_id, "enable_eval": request.app.state.enable_eval}
    )
    if not rows:
        raise unauthorized()
    row = rows[0]
    if row["first_id"] is None:
        return Route(stops=[])
    return Route(
        pickup=Point(lat=row["lat"], lng=row["lng"]) if row["needs_pickup"] else None,
        stops=[
            Stop(order_id=row["first_id"], added_minutes=0),
            Stop(order_id=row["second_id"], added_minutes=row["extra"]),
        ],
        outbound_metres=row["metres"],
        saved_metres=row["saved"],
    )
