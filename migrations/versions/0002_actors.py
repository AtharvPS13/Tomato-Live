"""Persist account roles, evaluation fixtures and rider capacity."""

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE actors (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            role text NOT NULL CHECK (role IN ('customer', 'restaurant', 'rider', 'admin')),
            enabled boolean NOT NULL DEFAULT true,
            is_eval boolean NOT NULL DEFAULT false,
            username text UNIQUE,
            password_hash text,
            origin geography(Point, 4326),
            created_at timestamptz NOT NULL DEFAULT now(),
            CHECK (
                (is_eval AND role <> 'admin' AND username IS NULL AND password_hash IS NULL
                    AND origin IS NOT NULL)
                OR (NOT is_eval AND username IS NOT NULL AND password_hash IS NOT NULL)
            )
        )
    """)
    op.execute("""
        CREATE TABLE rider_slots (
            rider_id uuid NOT NULL REFERENCES actors(id) ON DELETE CASCADE,
            slot_no integer NOT NULL CHECK (slot_no > 0),
            PRIMARY KEY (rider_id, slot_no)
        )
    """)


def downgrade() -> None:
    op.drop_table("rider_slots")
    op.drop_table("actors")
