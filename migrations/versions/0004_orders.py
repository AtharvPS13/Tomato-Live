"""Store order milestones, retry responses and dispatch reservations."""

from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE orders (
            id uuid PRIMARY KEY,
            customer_id uuid NOT NULL REFERENCES actors(id),
            restaurant_id uuid NOT NULL REFERENCES actors(id),
            pickup geography(Point, 4326) NOT NULL,
            dropoff geography(Point, 4326) NOT NULL,
            total bigint NOT NULL CHECK (total > 0),
            status text NOT NULL DEFAULT 'PLACED' CHECK (status IN
                ('PLACED', 'ACCEPTED', 'READY', 'PICKED_UP', 'DELIVERED', 'CANCELLED')),
            payment_status text NOT NULL DEFAULT 'PENDING'
                CHECK (payment_status IN ('PENDING', 'PAID')),
            needs_reconciliation boolean NOT NULL DEFAULT false,
            version bigint NOT NULL DEFAULT 1 CHECK (version > 0),
            placed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            accepted_at timestamptz,
            ready_at timestamptz,
            picked_up_at timestamptz,
            delivered_at timestamptz,
            cancelled_at timestamptz,
            cancellation_reason text,
            CHECK (status IN ('PLACED', 'CANCELLED') OR payment_status = 'PAID'),
            CHECK ((status = 'CANCELLED') = (cancelled_at IS NOT NULL)),
            CHECK ((status = 'CANCELLED') = (cancellation_reason IS NOT NULL))
        )
    """)
    op.execute("REVOKE UPDATE ON orders FROM tomato")
    op.execute("""
        GRANT UPDATE (status, payment_status, needs_reconciliation, version, accepted_at,
                      ready_at, picked_up_at, delivered_at, cancelled_at, cancellation_reason)
        ON orders TO tomato
    """)
    # Claim the key before creating the order. Both rows must exist at commit.
    op.execute("""
        CREATE TABLE order_requests (
            customer_id uuid NOT NULL REFERENCES actors(id),
            request_key text NOT NULL,
            digest bytea NOT NULL,
            order_id uuid NOT NULL UNIQUE REFERENCES orders(id)
                ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED,
            response jsonb NOT NULL,
            PRIMARY KEY (customer_id, request_key)
        )
    """)
    op.execute("""
        CREATE TABLE order_events (
            order_id uuid NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
            version bigint NOT NULL,
            kind text NOT NULL,
            actor_id uuid REFERENCES actors(id),
            occurred_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY (order_id, version)
        )
    """)
    op.execute("""
        CREATE TABLE offers (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            order_id uuid NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
            rider_id uuid NOT NULL,
            slot_no integer NOT NULL,
            state text NOT NULL DEFAULT 'PENDING' CHECK (state IN
                ('PENDING', 'ASSIGNED', 'EXPIRED', 'REVOKED', 'COMPLETED')),
            attempt_round integer NOT NULL DEFAULT 1,
            offered_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            expires_at timestamptz NOT NULL DEFAULT clock_timestamp() + interval '30 seconds',
            accepted_at timestamptz,
            released_at timestamptz,
            FOREIGN KEY (rider_id, slot_no) REFERENCES rider_slots(rider_id, slot_no),
            CHECK ((state IN ('PENDING', 'ASSIGNED')) = (released_at IS NULL))
        )
    """)
    op.execute("""
        CREATE UNIQUE INDEX one_live_offer_per_order ON offers(order_id)
        WHERE state IN ('PENDING', 'ASSIGNED')
    """)
    op.execute("""
        CREATE UNIQUE INDEX one_live_offer_per_slot ON offers(rider_id, slot_no)
        WHERE state IN ('PENDING', 'ASSIGNED')
    """)
    op.execute("CREATE INDEX due_offers ON offers(expires_at, id) WHERE state = 'PENDING'")
    op.execute("""
        ALTER TABLE dispatch_jobs
            ADD COLUMN order_id uuid REFERENCES orders(id) ON DELETE CASCADE,
            ADD COLUMN attempts integer NOT NULL DEFAULT 0,
            ADD COLUMN wait_reason text,
            ADD COLUMN failed_at timestamptz,
            ADD CONSTRAINT match_requires_order CHECK (kind <> 'match' OR order_id IS NOT NULL)
    """)
    op.execute("""
        CREATE UNIQUE INDEX one_match_job_per_order ON dispatch_jobs(order_id)
        WHERE kind = 'match' AND failed_at IS NULL
    """)


def downgrade() -> None:
    op.execute("DELETE FROM dispatch_jobs WHERE kind = 'match'")
    op.execute("""
        ALTER TABLE dispatch_jobs DROP COLUMN order_id, DROP COLUMN attempts,
            DROP COLUMN wait_reason, DROP COLUMN failed_at
    """)
    op.drop_table("offers")
    op.drop_table("order_events")
    op.drop_table("order_requests")
    op.drop_table("orders")
