"""Keep supply waits separate from technical retries and coalesce rider wakeups."""

from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE dispatch_jobs ADD COLUMN supply_waits integer NOT NULL DEFAULT 0")
    op.execute("CREATE INDEX offer_history ON offers (order_id, attempt_round DESC)")
    op.execute("CREATE INDEX ready_orders ON orders (ready_at, id) WHERE status = 'READY'")
    op.execute("""
        CREATE TABLE dispatch_wakeups (
            rider_id uuid PRIMARY KEY REFERENCES actors(id) ON DELETE CASCADE,
            due_at timestamptz NOT NULL DEFAULT clock_timestamp() + interval '250 milliseconds'
        )
    """)
    # A wakeup becomes visible only on commit. Never acquire a job lock here.
    op.execute("""
        CREATE FUNCTION signal_rider_supply() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            INSERT INTO dispatch_wakeups (rider_id) VALUES (NEW.rider_id)
            ON CONFLICT DO NOTHING;
            RETURN NULL;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER rider_online AFTER INSERT ON rider_locations
        FOR EACH ROW EXECUTE FUNCTION signal_rider_supply()
    """)
    op.execute("""
        CREATE TRIGGER rider_reconnected AFTER UPDATE ON rider_locations
        FOR EACH ROW WHEN (NEW.received_at >= OLD.received_at + interval '60 seconds')
        EXECUTE FUNCTION signal_rider_supply()
    """)
    op.execute("""
        CREATE TRIGGER slot_released AFTER UPDATE ON offers
        FOR EACH ROW WHEN (OLD.released_at IS NULL AND NEW.released_at IS NOT NULL)
        EXECUTE FUNCTION signal_rider_supply()
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER slot_released ON offers")
    op.execute("DROP TRIGGER rider_reconnected ON rider_locations")
    op.execute("DROP TRIGGER rider_online ON rider_locations")
    op.execute("DROP FUNCTION signal_rider_supply()")
    op.drop_table("dispatch_wakeups")
    op.drop_index("ready_orders")
    op.drop_index("offer_history")
    op.drop_column("dispatch_jobs", "supply_waits")
