"""Keep tracking hints transactional and estimate travel from the current GPS fix."""

from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE rider_locations ADD COLUMN speed_kmh double precision")
    op.execute("ALTER TABLE orders ADD COLUMN initial_eta_at timestamptz")
    op.execute("GRANT UPDATE (initial_eta_at) ON orders TO tomato")
    op.execute("""
        CREATE FUNCTION sample_rider_speed() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
            elapsed double precision := extract(epoch FROM NEW.received_at - OLD.received_at);
            speed double precision;
        BEGIN
            IF elapsed >= 60 THEN
                NEW.speed_kmh := NULL;
            ELSIF elapsed BETWEEN 2 AND 30 THEN
                speed := ST_Distance(NEW.position, OLD.position, false) * 3.6 / elapsed;
                -- Ignore stationary jitter and implausible jumps between fixes.
                IF speed BETWEEN 3 AND 60 THEN
                    NEW.speed_kmh := 0.75 * coalesce(OLD.speed_kmh, 20) + 0.25 * speed;
                END IF;
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER update_speed BEFORE UPDATE OF position ON rider_locations
        FOR EACH ROW EXECUTE FUNCTION sample_rider_speed()
    """)
    op.execute("""
        CREATE FUNCTION travel_minutes(
            pickup geography, dropoff geography, fix geography, picked boolean, speed float8
        ) RETURNS integer LANGUAGE sql IMMUTABLE AS $$
            SELECT CASE WHEN fix IS NOT NULL THEN greatest(1, ceil(
                CASE WHEN picked THEN ST_Distance(fix, dropoff, false)
                     ELSE ST_Distance(fix, pickup, false) + ST_Distance(pickup, dropoff, false)
                END * 1.25 * 60 / (1000 * coalesce(speed, 20))
                + CASE WHEN picked THEN 0 ELSE 2 END
            ))::integer END
        $$
    """)
    op.execute("""
        CREATE VIEW order_tracking WITH (security_invoker=true) AS
        SELECT o.id, o.customer_id, o.restaurant_id, o.status, o.payment_status, o.total, o.version,
               o.placed_at, o.accepted_at, o.ready_at, o.picked_up_at, o.delivered_at,
               o.cancelled_at, o.initial_eta_at, f.rider_id,
               l.revision, l.received_at, fix.stale,
               CASE WHEN NOT fix.stale THEN ST_Y(l.position::geometry) END AS lat,
               CASE WHEN NOT fix.stale THEN ST_X(l.position::geometry) END AS lng,
               CASE WHEN NOT fix.stale THEN travel_minutes(
                   o.pickup, o.dropoff, l.position, o.status='PICKED_UP', l.speed_kmh
               ) END AS eta_minutes
        FROM orders o
        LEFT JOIN offers f ON f.order_id=o.id AND f.state='ASSIGNED'
            AND o.status IN ('READY','PICKED_UP')
        LEFT JOIN rider_locations l ON l.rider_id=f.rider_id
        CROSS JOIN LATERAL (
            SELECT f.rider_id IS NOT NULL AND (
                l.received_at IS NULL OR l.received_at<=statement_timestamp()-interval '60 seconds'
            ) AS stale
        ) fix
    """)
    # Only opaque order IDs cross the channel. PostgreSQL publishes on commit.
    op.execute("""
        CREATE FUNCTION signal_tracking() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_TABLE_NAME='order_events' THEN
                PERFORM pg_notify('order_tracking', NEW.order_id::text);
            ELSE
                PERFORM pg_notify('order_tracking', f.order_id::text)
                FROM offers f WHERE f.rider_id=NEW.rider_id AND f.state='ASSIGNED';
            END IF;
            RETURN NULL;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER tracking_milestone AFTER INSERT ON order_events
        FOR EACH ROW EXECUTE FUNCTION signal_tracking()
    """)
    op.execute("""
        CREATE TRIGGER tracking_fix AFTER INSERT OR UPDATE ON rider_locations
        FOR EACH ROW EXECUTE FUNCTION signal_tracking()
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER tracking_fix ON rider_locations")
    op.execute("DROP TRIGGER tracking_milestone ON order_events")
    op.execute("DROP FUNCTION signal_tracking()")
    op.execute("DROP VIEW order_tracking")
    op.execute("DROP FUNCTION travel_minutes(geography,geography,geography,boolean,float8)")
    op.execute("DROP TRIGGER update_speed ON rider_locations")
    op.execute("DROP FUNCTION sample_rider_speed()")
    op.drop_column("orders", "initial_eta_at")
    op.drop_column("rider_locations", "speed_kmh")
