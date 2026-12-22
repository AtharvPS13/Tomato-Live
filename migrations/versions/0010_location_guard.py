"""Keep unconfirmed GPS jumps out of tracking, matching and speed estimates."""

from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE rider_locations
            ADD COLUMN pending_position geography(Point,4326),
            ADD COLUMN pending_at timestamptz,
            ADD CONSTRAINT pending_fix_pair
                CHECK ((pending_position IS NULL) = (pending_at IS NULL))
    """)
    op.execute("""
        CREATE FUNCTION screen_rider_fix() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
            elapsed float8 := extract(epoch FROM NEW.received_at - OLD.received_at);
            gap float8 := extract(epoch FROM NEW.received_at - OLD.pending_at);
            -- Allow 100 m of measurement error plus travel at up to 120 km/h.
            max_mps CONSTANT float8 := 120.0 / 3.6;
        BEGIN
            IF ST_DWithin(OLD.position, NEW.position, 100 + max_mps * elapsed, false) THEN
                NEW.pending_position := NULL;
                NEW.pending_at := NULL;
                RETURN NEW;
            END IF;

            IF gap BETWEEN 0 AND 15 AND ST_DWithin(
                OLD.pending_position, NEW.position, 100 + max_mps * gap, false
            ) THEN
                -- A fast retry must neither confirm the jump nor restart the timer.
                IF gap >= 2 THEN
                    NEW.pending_position := NULL;
                    NEW.pending_at := NULL;
                    NEW.speed_kmh := NULL;
                    RETURN NEW;
                END IF;
            ELSE
                NEW.pending_position := NEW.position;
                NEW.pending_at := NEW.received_at;
            END IF;

            -- Preserve the new sequence watermark but keep the last trusted fix.
            NEW.position := OLD.position;
            NEW.received_at := OLD.received_at;
            NEW.revision := OLD.revision;
            RETURN NEW;
        END;
        $$
    """)
    # PostgreSQL runs this before update_speed in alphabetical order.
    op.execute("""
        CREATE TRIGGER screen_fix BEFORE UPDATE OF position ON rider_locations
        FOR EACH ROW EXECUTE FUNCTION screen_rider_fix()
    """)
    op.execute("DROP TRIGGER tracking_fix ON rider_locations")
    op.execute("""
        CREATE TRIGGER tracking_fix AFTER UPDATE ON rider_locations
        FOR EACH ROW WHEN (NEW.revision <> OLD.revision)
        EXECUTE FUNCTION signal_tracking()
    """)
    op.execute("""
        CREATE TRIGGER tracking_first_fix AFTER INSERT ON rider_locations
        FOR EACH ROW EXECUTE FUNCTION signal_tracking()
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER tracking_first_fix ON rider_locations")
    op.execute("DROP TRIGGER tracking_fix ON rider_locations")
    op.execute("""
        CREATE TRIGGER tracking_fix AFTER INSERT OR UPDATE ON rider_locations
        FOR EACH ROW EXECUTE FUNCTION signal_tracking()
    """)
    op.execute("DROP TRIGGER screen_fix ON rider_locations")
    op.execute("DROP FUNCTION screen_rider_fix()")
    op.drop_column("rider_locations", "pending_position")
    op.drop_column("rider_locations", "pending_at")
