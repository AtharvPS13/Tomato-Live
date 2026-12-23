"""Check the entire lifetime of reservations, including those released between polls."""

from sqlalchemy import text

from tests.fleet import Fleet


async def audit_reservations(fleet: Fleet, *, completed: int, live: int = 0) -> None:
    async with fleet.db.connect() as conn:
        result = await conn.execute(
            text("""
            WITH history AS (
                SELECT f.*, r.rider_capacity, o.payment_status,
                    lead(f.offered_at) OVER (PARTITION BY f.order_id ORDER BY f.offered_at)
                        AS next_offer,
                    tstzrange(f.offered_at, f.released_at, '[)') AS span
                FROM offers f JOIN actors r ON r.id=f.rider_id
                JOIN orders o ON o.id=f.order_id WHERE o.customer_id=:customer
            )
            SELECT
              (SELECT count(*) FROM history a JOIN history b ON a.id<b.id
                 AND a.order_id=b.order_id AND a.span && b.span) AS order_overlaps,
              (SELECT count(*) FROM history a JOIN history b ON a.id<b.id
                 AND a.rider_id=b.rider_id AND a.slot_no=b.slot_no
                 AND a.span && b.span) AS slot_overlaps,
              count(*) FILTER (WHERE slot_no>rider_capacity OR slot_no<1) AS bad_slots,
              count(*) FILTER (WHERE accepted_at>=expires_at) AS late_accepts,
              count(*) FILTER (WHERE payment_status<>'PAID') AS unpaid_offers,
              (SELECT count(*) FROM order_events e JOIN orders o ON e.order_id=o.id
                 WHERE o.customer_id=:customer AND e.kind IN ('ACCEPTED','ASSIGNED')
                 AND NOT EXISTS (SELECT 1 FROM order_events p WHERE p.order_id=e.order_id
                     AND p.kind='PAYMENT_SUCCEEDED' AND p.version<e.version)) AS unpaid_accepts,
              (SELECT count(*) FROM history WHERE accepted_at IS NOT NULL) -
              (SELECT count(DISTINCT order_id) FROM history WHERE accepted_at IS NOT NULL)
                 AS double_assignments,
              count(*) FILTER (WHERE released_at IS NULL) AS live_slots,
              count(*) FILTER (WHERE state='EXPIRED') AS expired,
              percentile_cont(0.95) WITHIN GROUP (
                  ORDER BY extract(epoch FROM next_offer-expires_at)
              ) FILTER (WHERE state='EXPIRED') AS retry_p95,
              count(*) FILTER (WHERE state='COMPLETED') AS completed
            FROM history
        """),
            {"customer": fleet.customer},
        )
    counts = dict(result.mappings().one())
    print(counts, flush=True)
    expired = counts.pop("expired")
    retry_p95 = counts.pop("retry_p95")
    if expired and completed and not live:
        assert retry_p95 is not None
    assert counts.pop("completed") == completed
    assert counts.pop("live_slots") == live
    assert not any(counts.values()), counts
