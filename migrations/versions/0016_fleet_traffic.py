"""Estimate shared local slowdowns from fresh, trusted fleet samples."""

from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None

SLOT_ARGS = "(uuid,integer,uuid[],boolean,timestamptz)"
CELLS = "fleet_cells(geography,integer,uuid,timestamptz)"
SECONDS = "fleet_seconds(float8,float8,float8)"


def upgrade() -> None:
    # One current fix per rider. Include normal or uncertain motion as a vote
    # against congestion. The margin covers cells crossing the pickup radius.
    op.execute("""
        CREATE FUNCTION fleet_cells(
            centre geography, radius_m integer, scope_id uuid, observed timestamptz
        ) RETURNS TABLE (cell text, kmh float8)
        LANGUAGE sql STABLE ROWS 16 AS $$
            SELECT ST_GeoHash(loc.position::geometry,6),
                   percentile_disc(0.5) WITHIN GROUP (ORDER BY coalesce(loc.pickup_kmh,20))
            FROM rider_locations loc
            JOIN actors a ON a.id=loc.rider_id
            JOIN actors scope ON scope.id=scope_id
                AND scope.is_eval=a.is_eval AND scope.is_demo=a.is_demo
            WHERE a.role='rider' AND a.enabled AND loc.pending_position IS NULL
              AND loc.received_at > observed - interval '30 seconds'
              AND ST_DWithin(loc.position,centre,radius_m + 1500,false)
            GROUP BY 1
            HAVING count(loc.pickup_kmh) >= 4 AND count(loc.pickup_kmh)*2 > count(*)
        $$
    """)
    # Cap the shared penalty to the next 600 metres. A rider who is already
    # moving more slowly than the cell median incurs no duplicate penalty.
    op.execute("""
        CREATE FUNCTION fleet_seconds(metres float8, speed float8, local_kmh float8)
        RETURNS float8 LANGUAGE sql IMMUTABLE AS $$
            SELECT metres * 4.5 / coalesce(speed,20)
                 + least(metres,600) * 4.5
                   * greatest(0, 1.0/local_kmh - 1.0/coalesce(speed,20))
        $$
    """)
    op.execute(f"ALTER FUNCTION nearest_free_slot{SLOT_ARGS} RENAME TO baseline_free_slot")
    op.execute("""
        CREATE FUNCTION nearest_free_slot(
            p_order uuid, p_radius integer, p_excluded uuid[], p_retry boolean, p_now timestamptz
        ) RETURNS TABLE (rider_id uuid, slot_no integer)
        LANGUAGE plpgsql STABLE AS $$
        BEGIN
            IF current_setting('tomato.pickup_eta',true) IS DISTINCT FROM 'fleet' THEN
                RETURN QUERY SELECT * FROM baseline_free_slot(
                    p_order,p_radius,p_excluded,p_retry,p_now
                );
                RETURN;
            END IF;
            RETURN QUERY
            WITH area AS MATERIALIZED (
                SELECT c.* FROM orders source
                CROSS JOIN LATERAL fleet_cells(
                    source.pickup,p_radius,source.restaurant_id,p_now
                ) c WHERE source.id=p_order
            )
            SELECT a.id, slot.slot_no
            FROM orders o
            JOIN actors restaurant ON restaurant.id=o.restaurant_id
            JOIN rider_locations loc ON ST_DWithin(loc.position,o.pickup,p_radius,false)
            JOIN actors a ON a.id=loc.rider_id AND a.is_eval=restaurant.is_eval
                AND a.is_demo=restaurant.is_demo
            LEFT JOIN area ON area.cell=ST_GeoHash(loc.position::geometry,6)
            JOIN LATERAL (
                SELECT s.slot_no FROM rider_slots s
                WHERE s.rider_id=a.id AND NOT EXISTS (
                    SELECT 1 FROM offers r
                    WHERE r.rider_id=s.rider_id AND r.slot_no=s.slot_no
                        AND r.state IN ('PENDING','ASSIGNED')
                )
                ORDER BY s.slot_no LIMIT 1
            ) slot ON true
            WHERE o.id=p_order AND a.enabled AND a.role='rider'
                AND loc.received_at > p_now - interval '60 seconds'
                AND (p_retry OR a.id <> ALL(p_excluded))
            ORDER BY a.id=ANY(p_excluded),
                greatest(
                    (loc.position <-> o.pickup) * 4.5 / 20,
                    fleet_seconds(loc.position <-> o.pickup,
                        CASE WHEN loc.received_at > p_now - interval '30 seconds'
                             THEN loc.pickup_kmh END,
                        area.kmh) - 15
                ),
                loc.position <-> o.pickup, a.id
            LIMIT 1;
        END;
        $$
    """)
    for signature in (CELLS, SECONDS, f"nearest_free_slot{SLOT_ARGS}"):
        op.execute(f"REVOKE EXECUTE ON FUNCTION {signature} FROM PUBLIC")
        op.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO tomato")


def downgrade() -> None:
    op.execute(f"DROP FUNCTION nearest_free_slot{SLOT_ARGS}")
    op.execute(f"ALTER FUNCTION baseline_free_slot{SLOT_ARGS} RENAME TO nearest_free_slot")
    op.execute(f"DROP FUNCTION {SECONDS}")
    op.execute(f"DROP FUNCTION {CELLS}")
