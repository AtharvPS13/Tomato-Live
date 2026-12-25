"""Store itemized receipts, index role inboxes and isolate demo dispatch."""

from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def slot_function(*, isolate: bool) -> None:
    # Preserve the 0008 ranking, signature and grants on both upgrade and rollback.
    boundary = "AND a.is_demo = restaurant.is_demo" if isolate else ""
    op.execute(f"""
        CREATE OR REPLACE FUNCTION nearest_free_slot(
            p_order uuid, p_radius integer, p_excluded uuid[], p_retry boolean, p_now timestamptz
        ) RETURNS TABLE (rider_id uuid, slot_no integer)
        LANGUAGE sql STABLE AS $$
            SELECT a.id, slot.slot_no
            FROM orders o
            JOIN actors restaurant ON restaurant.id = o.restaurant_id
            JOIN rider_locations loc ON ST_DWithin(loc.position, o.pickup, p_radius, false)
            JOIN actors a ON a.id = loc.rider_id AND a.is_eval = restaurant.is_eval {boundary}
            JOIN LATERAL (
                SELECT s.slot_no FROM rider_slots s
                WHERE s.rider_id = a.id AND NOT EXISTS (
                    SELECT 1 FROM offers r
                    WHERE r.rider_id = s.rider_id AND r.slot_no = s.slot_no
                        AND r.state IN ('PENDING','ASSIGNED')
                )
                ORDER BY s.slot_no LIMIT 1
            ) slot ON true
            WHERE o.id = p_order AND a.enabled AND a.role = 'rider'
                AND loc.received_at > p_now - interval '60 seconds'
                AND (p_retry OR a.id <> ALL(p_excluded))
            ORDER BY a.id = ANY(p_excluded), loc.position <-> o.pickup, a.id
            LIMIT 1
        $$
    """)


def upgrade() -> None:
    op.execute("""
        ALTER TABLE actors
            ADD COLUMN menu_key text CHECK (menu_key IS NULL OR role='restaurant'),
            ADD COLUMN is_demo boolean NOT NULL DEFAULT false,
            ADD CONSTRAINT demo_accounts CHECK (
                NOT is_demo OR (NOT is_eval AND role <> 'admin' AND username LIKE 'demo:%'
                    AND (role <> 'restaurant' OR menu_key IS NOT NULL))
            )
    """)
    op.execute("ALTER TABLE orders ADD COLUMN basket jsonb")
    op.execute("CREATE INDEX kitchen_orders ON orders (restaurant_id, placed_at DESC, id DESC)")
    op.execute("CREATE INDEX customer_orders ON orders (customer_id, placed_at DESC, id DESC)")
    slot_function(isolate=True)


def downgrade() -> None:
    # Old versions cannot isolate demo traffic or reconstruct the contents of a receipt.
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM actors WHERE is_demo OR menu_key IS NOT NULL)
                OR EXISTS (SELECT FROM orders WHERE basket IS NOT NULL) THEN
                RAISE EXCEPTION 'Storefront data exists. Restore a pre-upgrade backup instead.';
            END IF;
        END $$
    """)
    slot_function(isolate=False)
    op.drop_index("kitchen_orders")
    op.drop_index("customer_orders")
    op.drop_column("orders", "basket")
    op.drop_column("actors", "menu_key")
    op.drop_column("actors", "is_demo")
