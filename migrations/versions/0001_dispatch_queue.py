"""Enable PostGIS and create the dispatch queue."""

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS postgis")
    op.execute("""
        CREATE TABLE dispatch_jobs (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            kind text NOT NULL,
            payload jsonb NOT NULL DEFAULT '{}',
            run_at timestamptz NOT NULL DEFAULT now()
        )
    """)
    op.execute("CREATE INDEX dispatch_due ON dispatch_jobs (kind, run_at, id)")


def downgrade() -> None:
    # The extension may have been provisioned independently of this application.
    op.drop_table("dispatch_jobs")
