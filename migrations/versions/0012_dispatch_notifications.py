"""Wake idle dispatch on committed changes only. No customer data in payloads."""

from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE INDEX wakeup_due ON dispatch_wakeups(due_at)")
    op.execute("""
        CREATE FUNCTION signal_dispatch() RETURNS trigger LANGUAGE plpgsql
        SET search_path=pg_catalog,pg_temp AS $$
        BEGIN
            PERFORM pg_notify('tomato_dispatch', '');
            RETURN NULL;
        END;
        $$
    """)
    # Same-channel notifications with identical payloads coalesce within the transaction.
    op.execute("""
        CREATE TRIGGER dispatch_insert AFTER INSERT ON dispatch_jobs
        FOR EACH ROW WHEN (NEW.kind IN ('match','probe')) EXECUTE FUNCTION signal_dispatch()
    """)
    op.execute("""
        CREATE TRIGGER dispatch_advance AFTER UPDATE ON dispatch_jobs
        FOR EACH ROW WHEN (NEW.run_at < OLD.run_at OR
                           (OLD.failed_at IS NOT NULL AND NEW.failed_at IS NULL))
        EXECUTE FUNCTION signal_dispatch()
    """)
    op.execute("""
        CREATE TRIGGER dispatch_supply AFTER INSERT OR UPDATE OF due_at ON dispatch_wakeups
        FOR EACH ROW EXECUTE FUNCTION signal_dispatch()
    """)
    op.execute("""
        CREATE TRIGGER dispatch_pending AFTER INSERT OR UPDATE OF expires_at,state ON offers
        FOR EACH ROW WHEN (NEW.state='PENDING') EXECUTE FUNCTION signal_dispatch()
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER dispatch_pending ON offers")
    op.execute("DROP TRIGGER dispatch_supply ON dispatch_wakeups")
    op.execute("DROP TRIGGER dispatch_advance ON dispatch_jobs")
    op.execute("DROP TRIGGER dispatch_insert ON dispatch_jobs")
    op.execute("DROP FUNCTION signal_dispatch()")
    op.drop_index("wakeup_due")
