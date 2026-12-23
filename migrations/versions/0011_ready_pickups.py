"""Bound the spatial search for waiting jobs at newly available riders."""

from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE INDEX ready_pickups ON orders USING gist (pickup) WHERE status='READY'")


def downgrade() -> None:
    op.execute("DROP INDEX ready_pickups")
