"""Use sustained slow movement as an optional pickup delay estimate."""

from alembic import op

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None


def speed_function(*, pickup: bool) -> None:
    # screen_fix runs first. A held jump keeps the previous trusted revision.
    sample = ""
    if pickup:
        sample = """
            IF NEW.revision <> OLD.revision THEN
                NEW.slow_kmh := CASE WHEN speed >= 3 AND speed < 20 THEN speed END;
                NEW.pickup_kmh := CASE
                    WHEN OLD.slow_kmh IS NOT NULL AND NEW.slow_kmh IS NOT NULL
                    THEN greatest(10, OLD.slow_kmh, NEW.slow_kmh)
                END;
            END IF;
        """
    op.execute(f"""
        CREATE OR REPLACE FUNCTION sample_rider_speed() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
            elapsed double precision := extract(epoch FROM NEW.received_at - OLD.received_at);
            speed double precision;
        BEGIN
            IF elapsed >= 60 THEN
                NEW.speed_kmh := NULL;
            ELSIF elapsed BETWEEN 2 AND 30 THEN
                speed := ST_Distance(NEW.position, OLD.position, false) * 3.6 / elapsed;
                IF speed BETWEEN 3 AND 60 THEN
                    NEW.speed_kmh := 0.75 * coalesce(OLD.speed_kmh, 20) + 0.25 * speed;
                END IF;
            END IF;
            {sample}
            RETURN NEW;
        END;
        $$
    """)


def slot_function(*, pickup: bool) -> None:
    # A shared score for the initial lookup and the recheck under the rider lock.
    # Metres * 1.25 * 3.6 / km/h gives seconds. Ignore the first 15s of delay.
    score = ""
    if pickup:
        score = """
                CASE WHEN (SELECT current_setting('tomato.pickup_eta', true)) = 'on' THEN
                    CASE WHEN loc.pickup_kmh IS NOT NULL
                            AND loc.received_at > p_now - interval '30 seconds'
                        THEN greatest(
                            (loc.position <-> o.pickup) * 4.5 / 20,
                            (loc.position <-> o.pickup) * 4.5 / loc.pickup_kmh - 15
                        )
                        ELSE (loc.position <-> o.pickup) * 4.5 / 20
                    END
                END,
        """
    op.execute(f"""
        CREATE OR REPLACE FUNCTION nearest_free_slot(
            p_order uuid, p_radius integer, p_excluded uuid[], p_retry boolean, p_now timestamptz
        ) RETURNS TABLE (rider_id uuid, slot_no integer)
        LANGUAGE sql STABLE AS $$
            SELECT a.id, slot.slot_no
            FROM orders o
            JOIN actors restaurant ON restaurant.id = o.restaurant_id
            JOIN rider_locations loc ON ST_DWithin(loc.position, o.pickup, p_radius, false)
            JOIN actors a ON a.id = loc.rider_id AND a.is_eval = restaurant.is_eval
                AND a.is_demo = restaurant.is_demo
            JOIN LATERAL (
                SELECT s.slot_no FROM rider_slots s
                WHERE s.rider_id = a.id AND NOT EXISTS (
                    SELECT 1 FROM offers r
                    WHERE r.rider_id = s.rider_id AND r.slot_no = s.slot_no
                        AND r.state IN ('PENDING','ASSIGNED')
                )
                ORDER BY s.slot_no LIMIT 1
            ) slot ON true
            WHERE o.id = p_order AND a.enabled AND a.role = 'rider'
                AND loc.received_at > p_now - interval '60 seconds'
                AND (p_retry OR a.id <> ALL(p_excluded))
            ORDER BY a.id = ANY(p_excluded), {score} loc.position <-> o.pickup, a.id
            LIMIT 1
        $$
    """)


def upgrade() -> None:
    op.execute("""
        ALTER TABLE rider_locations
            ADD COLUMN slow_kmh float8 CHECK (slow_kmh >= 3 AND slow_kmh < 20),
            ADD COLUMN pickup_kmh float8 CHECK (pickup_kmh >= 10 AND pickup_kmh < 20)
    """)
    speed_function(pickup=True)
    slot_function(pickup=True)


def downgrade() -> None:
    slot_function(pickup=False)
    speed_function(pickup=False)
    op.execute("ALTER TABLE rider_locations DROP COLUMN pickup_kmh, DROP COLUMN slow_kmh")
