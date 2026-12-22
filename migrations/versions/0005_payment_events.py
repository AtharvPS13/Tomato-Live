"""Retain one verified success per provider event and order."""

from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE payment_events (
            event_id text PRIMARY KEY,
            order_id uuid NOT NULL UNIQUE REFERENCES orders(id) ON DELETE CASCADE,
            amount bigint NOT NULL CHECK (amount > 0),
            body_digest bytea NOT NULL,
            outcome text NOT NULL CHECK (outcome IN ('APPLIED', 'RECONCILE')),
            received_at timestamptz NOT NULL DEFAULT clock_timestamp()
        )
    """)
    op.execute("REVOKE UPDATE, DELETE ON payment_events FROM tomato")


def downgrade() -> None:
    op.drop_table("payment_events")
