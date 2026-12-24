"""Run an order transition under database locks in one client round trip."""

from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None

SIGNATURE = "transition_order(uuid,uuid,text,boolean,text,text)"


def upgrade() -> None:
    # VOLATILE gives each lookup after a row lock a fresh READ COMMITTED snapshot.
    # The caller retains its normal restricted privileges throughout.
    op.execute("""
        CREATE FUNCTION transition_order(
            p_order uuid, p_actor uuid, p_role text, p_eval boolean, p_target text, p_reason text
        ) RETURNS jsonb LANGUAGE plpgsql VOLATILE SECURITY INVOKER
        SET lock_timeout='1s' AS $$
        DECLARE
            target orders%ROWTYPE;
            reservation offers%ROWTYPE;
            stamp timestamptz;
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM actors WHERE id=p_actor AND role=p_role AND enabled
                    AND (NOT is_eval OR p_eval)
            ) THEN
                RETURN '{"error":"credentials"}';
            END IF;

            -- A rider cannot lock or discover another rider's order.
            SELECT * INTO target FROM orders WHERE id=p_order AND (
                p_role<>'rider' OR EXISTS (
                    SELECT 1 FROM offers WHERE order_id=p_order AND rider_id=p_actor
                        AND state='ASSIGNED'
                )
            ) FOR UPDATE;
            IF NOT FOUND THEN
                IF p_role='rider' THEN RETURN '{"error":"denied"}'; END IF;
                RETURN '{"error":"missing"}';
            END IF;

            IF p_target IN ('CANCELLED','PICKED_UP','DELIVERED') THEN
                SELECT * INTO reservation FROM offers WHERE order_id=p_order
                    AND state IN ('PENDING','ASSIGNED');
            END IF;

            IF p_target='CANCELLED' THEN
                IF p_role='customer' AND p_actor=target.customer_id THEN
                    IF target.status<>'PLACED' THEN RETURN '{"error":"cancel"}'; END IF;
                ELSIF p_role='admin' OR
                    (p_role='restaurant' AND p_actor=target.restaurant_id) THEN
                    IF target.status NOT IN ('PLACED','ACCEPTED','READY') THEN
                        RETURN '{"error":"cancel"}';
                    END IF;
                ELSE
                    RETURN '{"error":"denied"}';
                END IF;
            ELSE
                IF p_target IN ('ACCEPTED','READY') THEN
                    IF p_role<>'restaurant' OR p_actor<>target.restaurant_id THEN
                        RETURN '{"error":"denied"}';
                    END IF;
                ELSIF p_role<>'rider' OR reservation.state IS DISTINCT FROM 'ASSIGNED'
                      OR reservation.rider_id IS DISTINCT FROM p_actor THEN
                    RETURN '{"error":"denied"}';
                END IF;
                IF target.payment_status<>'PAID' OR p_target IS NULL OR
                   (target.status, p_target) NOT IN (
                       ('PLACED','ACCEPTED'), ('ACCEPTED','READY'),
                       ('READY','PICKED_UP'), ('PICKED_UP','DELIVERED')
                   ) THEN
                    RETURN '{"error":"transition"}';
                END IF;
            END IF;

            IF reservation.id IS NOT NULL AND p_target IN ('CANCELLED','DELIVERED') THEN
                PERFORM id FROM actors WHERE id=reservation.rider_id FOR NO KEY UPDATE;
                UPDATE offers SET released_at=clock_timestamp(),
                    state=CASE WHEN p_target='DELIVERED' THEN 'COMPLETED' ELSE 'REVOKED' END
                WHERE id=reservation.id AND state=reservation.state;
                IF NOT FOUND THEN RETURN '{"error":"reservation"}'; END IF;
            END IF;

            stamp := clock_timestamp();
            UPDATE orders SET status=p_target, version=version+1, cancellation_reason=p_reason,
                needs_reconciliation=(p_target='CANCELLED' AND payment_status='PAID'),
                accepted_at=CASE WHEN p_target='ACCEPTED' THEN stamp ELSE accepted_at END,
                ready_at=CASE WHEN p_target='READY' THEN stamp ELSE ready_at END,
                picked_up_at=CASE WHEN p_target='PICKED_UP' THEN stamp ELSE picked_up_at END,
                delivered_at=CASE WHEN p_target='DELIVERED' THEN stamp ELSE delivered_at END,
                cancelled_at=CASE WHEN p_target='CANCELLED' THEN stamp ELSE cancelled_at END
            WHERE id=p_order RETURNING * INTO STRICT target;
            INSERT INTO order_events (order_id,version,kind,actor_id)
            VALUES (p_order,target.version,p_target,p_actor);
            IF p_target='READY' THEN
                INSERT INTO dispatch_jobs (kind,order_id) VALUES ('match',p_order);
            END IF;
            RETURN jsonb_build_object('id',p_order, 'status',target.status, 'total',target.total,
                'payment_status',target.payment_status, 'version',target.version);
        END;
        $$
    """)
    op.execute(f"REVOKE EXECUTE ON FUNCTION {SIGNATURE} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION {SIGNATURE} TO tomato")

    # Expiry and acceptance must share a single decision under the same locks.
    # A NULL caller is a sweep and is never allowed to accept.
    op.execute("""
        CREATE FUNCTION resolve_offer(p_offer uuid, p_caller uuid)
        RETURNS jsonb LANGUAGE plpgsql VOLATILE SECURITY INVOKER AS $$
        DECLARE
            job uuid;
            rider uuid;
            stage text;
            current_offer offers%ROWTYPE;
            outcome text;
            stamp timestamptz;
            next_version bigint;
            receipt jsonb;
        BEGIN
            IF p_caller IS NOT NULL THEN
                PERFORM set_config('lock_timeout','1s',true);
            END IF;
            SELECT f.order_id, f.rider_id, o.status INTO job, rider, stage
            FROM offers f JOIN orders o ON o.id=f.order_id
            WHERE f.id=p_offer AND (p_caller IS NULL OR f.rider_id=p_caller)
            FOR UPDATE OF o;
            IF NOT FOUND THEN
                IF p_caller IS NOT NULL THEN RETURN '{"error":"denied"}'; END IF;
                RETURN NULL;
            END IF;

            PERFORM id FROM actors WHERE id=rider FOR NO KEY UPDATE;
            SELECT * INTO current_offer FROM offers
            WHERE id=p_offer AND rider_id=rider AND order_id=job FOR UPDATE;
            IF NOT FOUND THEN RETURN NULL; END IF;
            receipt := jsonb_build_object('offer_id',p_offer,'order_id',job);
            IF current_offer.state='ASSIGNED' AND p_caller IS NOT NULL THEN
                RETURN receipt;
            END IF;
            IF current_offer.state<>'PENDING' OR stage<>'READY' THEN RETURN NULL; END IF;

            -- Read the clock and the latest committed fix only after all lock waits.
            stamp := clock_timestamp();
            IF current_offer.expires_at<=stamp THEN
                outcome := 'EXPIRED';
            ELSIF NOT EXISTS (
                SELECT FROM rider_locations l JOIN actors a ON a.id=l.rider_id
                WHERE a.id=rider AND a.enabled AND l.received_at>stamp-interval '60 seconds'
            ) THEN
                outcome := 'REVOKED';
            ELSIF p_caller IS NOT NULL THEN
                outcome := 'ASSIGNED';
            ELSE
                RETURN NULL;
            END IF;

            UPDATE offers SET state=outcome,
                accepted_at=CASE WHEN outcome='ASSIGNED' THEN stamp END,
                released_at=CASE WHEN outcome<>'ASSIGNED' THEN stamp END
            WHERE id=p_offer;
            UPDATE orders SET version=version+1,
                initial_eta_at=coalesce(initial_eta_at, CASE WHEN outcome='ASSIGNED' THEN
                    stamp + make_interval(mins => (
                        SELECT travel_minutes(pickup,dropoff,l.position,false,l.speed_kmh)
                        FROM rider_locations l WHERE l.rider_id=rider
                    ))
                END)
            WHERE id=job RETURNING version INTO STRICT next_version;
            INSERT INTO order_events(order_id,version,kind,actor_id)
            VALUES (job,next_version,CASE outcome
                WHEN 'EXPIRED' THEN 'OFFER_EXPIRED'
                WHEN 'REVOKED' THEN 'RIDER_OFFLINE'
                ELSE 'ASSIGNED' END,rider);
            IF outcome='ASSIGNED' THEN RETURN receipt; END IF;
            INSERT INTO dispatch_jobs(kind,order_id) VALUES ('match',job);
            RETURN NULL;
        END;
        $$
    """)
    op.execute("REVOKE EXECUTE ON FUNCTION resolve_offer(uuid,uuid) FROM PUBLIC")
    op.execute("GRANT EXECUTE ON FUNCTION resolve_offer(uuid,uuid) TO tomato")


def downgrade() -> None:
    op.execute("DROP FUNCTION resolve_offer(uuid,uuid)")
    op.execute(f"DROP FUNCTION {SIGNATURE}")
