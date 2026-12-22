"""Perform both rider rankings and the reservation in one database call."""

from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE FUNCTION nearest_free_slot(
            p_order uuid, p_radius integer, p_excluded uuid[], p_retry boolean, p_now timestamptz
        ) RETURNS TABLE (rider_id uuid, slot_no integer)
        LANGUAGE sql STABLE AS $$
            SELECT a.id, slot.slot_no
            FROM orders o
            JOIN actors restaurant ON restaurant.id = o.restaurant_id
            JOIN rider_locations loc ON ST_DWithin(loc.position, o.pickup, p_radius, false)
            JOIN actors a ON a.id = loc.rider_id AND a.is_eval = restaurant.is_eval
            JOIN LATERAL (
                SELECT s.slot_no FROM rider_slots s
                WHERE s.rider_id = a.id AND NOT EXISTS (
                    SELECT 1 FROM offers r
                    WHERE r.rider_id = s.rider_id AND r.slot_no = s.slot_no
                        AND r.state IN ('PENDING', 'ASSIGNED')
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
    # VOLATILE gives successive SQL statements fresh READ COMMITTED snapshots,
    # including the lookup immediately after a wait on a rider profile.
    op.execute("""
        CREATE FUNCTION reserve_dispatch(p_job bigint, p_radius integer)
        RETURNS text LANGUAGE plpgsql VOLATILE AS $$
        DECLARE
            target uuid;
            stage text;
            skipped uuid[];
            retry boolean;
            round_no integer;
            candidate record;
            checked record;
            next_version bigint;
        BEGIN
            SELECT order_id INTO STRICT target FROM dispatch_jobs
                WHERE id=p_job AND kind='match' AND failed_at IS NULL FOR UPDATE;
            SELECT status INTO STRICT stage FROM orders WHERE id=target FOR UPDATE;
            IF stage <> 'READY' OR EXISTS (
                SELECT 1 FROM offers WHERE order_id=target AND state IN ('PENDING','ASSIGNED')
            ) THEN
                DELETE FROM dispatch_jobs WHERE id=p_job;
                RETURN 'DISCARDED';
            END IF;

            SELECT attempt_round, array_agg(rider_id),
                   max(released_at) + interval '5 seconds' <= clock_timestamp()
            INTO round_no, skipped, retry
            FROM offers WHERE order_id=target AND state IN ('EXPIRED','REVOKED')
            GROUP BY attempt_round ORDER BY attempt_round DESC LIMIT 1;
            IF NOT FOUND THEN
                round_no := 1;
                skipped := '{}';
                retry := false;
            END IF;

            FOR attempt IN 1..3 LOOP
                SELECT * INTO candidate FROM nearest_free_slot(
                    target, p_radius, skipped, retry, clock_timestamp()
                );
                IF NOT FOUND THEN
                    RETURN 'NO_SUPPLY';
                END IF;
                BEGIN
                    PERFORM id FROM actors WHERE id=candidate.rider_id FOR NO KEY UPDATE;
                    SELECT * INTO checked FROM nearest_free_slot(
                        target, p_radius, skipped, retry, clock_timestamp()
                    );
                    IF NOT FOUND OR checked IS DISTINCT FROM candidate THEN
                        RAISE SQLSTATE 'PT001' USING MESSAGE = 'Rider or slot changed';
                    END IF;
                    IF checked.rider_id = ANY(skipped) THEN
                        round_no := round_no + 1;
                    END IF;
                    INSERT INTO offers (order_id, rider_id, slot_no, attempt_round)
                    VALUES (target, checked.rider_id, checked.slot_no, round_no);
                    UPDATE orders SET version=version+1 WHERE id=target
                        RETURNING version INTO next_version;
                    INSERT INTO order_events (order_id,version,kind,actor_id)
                    VALUES (target,next_version,'OFFERED',checked.rider_id);
                    DELETE FROM dispatch_jobs WHERE id=p_job;
                    RETURN 'OFFERED';
                EXCEPTION WHEN SQLSTATE 'PT001' THEN
                    -- Roll back only this attempt and release the old rider lock.
                    CONTINUE;
                END;
            END LOOP;
            RETURN 'CONTENTION';
        END;
        $$
    """)


def downgrade() -> None:
    op.execute("DROP FUNCTION reserve_dispatch(bigint,integer)")
    op.execute("DROP FUNCTION nearest_free_slot(uuid,integer,uuid[],boolean,timestamptz)")
