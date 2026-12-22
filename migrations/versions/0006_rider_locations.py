"""Store the latest server-received position per rider."""

from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE rider_locations (
            rider_id uuid PRIMARY KEY REFERENCES actors(id) ON DELETE CASCADE,
            position geography(Point, 4326) NOT NULL,
            received_at timestamptz NOT NULL DEFAULT statement_timestamp(),
            revision bigint NOT NULL DEFAULT 1 CHECK (revision > 0),
            device_sequence bigint CHECK (device_sequence >= 0)
        )
    """)
    op.execute("CREATE INDEX rider_locations_position ON rider_locations USING gist(position)")
    op.execute("""
        INSERT INTO rider_locations (rider_id, position, received_at)
        SELECT id, origin, created_at FROM actors WHERE role = 'rider' AND is_eval
    """)


def downgrade() -> None:
    op.drop_table("rider_locations")
