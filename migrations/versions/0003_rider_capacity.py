"""Provision immutable rider slots when inserting actors."""

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE actors ADD COLUMN rider_capacity integer")
    # Preserve existing slots. Gaps, missing slots and non-rider slots fail the check below.
    op.execute("""
        UPDATE actors AS a
        SET rider_capacity = CASE WHEN s.total = s.last_slot THEN s.last_slot ELSE 0 END
        FROM (
            SELECT rider_id, count(*) AS total, max(slot_no) AS last_slot
            FROM rider_slots GROUP BY rider_id
        ) AS s
        WHERE a.id = s.rider_id
    """)
    op.execute("""
        ALTER TABLE actors ADD CONSTRAINT valid_rider_capacity CHECK (
            (role = 'rider' AND rider_capacity IS NOT NULL AND rider_capacity BETWEEN 1 AND 20)
            OR (role <> 'rider' AND rider_capacity IS NULL)
        )
    """)

    # One insert for the whole evaluation batch, also used for single console accounts.
    op.execute("""
        CREATE FUNCTION provision_rider_slots() RETURNS trigger
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            INSERT INTO public.rider_slots (rider_id, slot_no)
            SELECT a.id, s.slot_no
            FROM new_actors AS a
            CROSS JOIN LATERAL generate_series(1, a.rider_capacity) AS s(slot_no)
            WHERE a.role = 'rider';
            RETURN NULL;
        END;
        $$
    """)
    op.execute("REVOKE ALL ON FUNCTION provision_rider_slots() FROM PUBLIC")
    op.execute("""
        CREATE TRIGGER provision_rider_slots AFTER INSERT ON actors
        REFERENCING NEW TABLE AS new_actors
        FOR EACH STATEMENT EXECUTE FUNCTION provision_rider_slots()
    """)
    op.execute("REVOKE INSERT, UPDATE, DELETE ON rider_slots FROM tomato")
    op.execute("REVOKE UPDATE ON actors FROM tomato")
    op.execute("GRANT UPDATE (enabled, username, password_hash, origin) ON actors TO tomato")


def downgrade() -> None:
    op.execute("DROP TRIGGER provision_rider_slots ON actors")
    op.execute("DROP FUNCTION provision_rider_slots()")
    op.execute("REVOKE UPDATE (enabled, username, password_hash, origin) ON actors FROM tomato")
    op.execute("GRANT UPDATE ON actors TO tomato")
    op.execute("GRANT INSERT, UPDATE, DELETE ON rider_slots TO tomato")
    op.drop_column("actors", "rider_capacity")
