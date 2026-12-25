# Dispatch health API

The operator snapshot explains whether the matching system has available riders or a backlog. It uses the same 60-second heartbeat cutoff and live slot reservations as dispatch, rather than maintaining independent counters.

## Try it

Provision an admin account using the existing console provisioning command. Log in through the normal password endpoint, then use its bearer token:

```sh
curl -H "Authorization: Bearer $ADMIN_TOKEN" \
  "$API_BASE/api/admin/dispatch-health?scope=regular"
```

| Fields | Interpretation |
| --- | --- |
| enabled_riders, online_riders, offline_riders, disabled_riders | Account availability and GPS heartbeat freshness |
| total_slots, online_slots, occupied_slots, available_online_slots | Capacity, including slots held by pending or assigned offers |
| pending_offers, assigned_offers | Breakdown of live reservations |
| queued_jobs, due_jobs | Non-quarantined matching jobs for READY orders, and the subset eligible to run now |
| supply_waiting_jobs | Non-quarantined jobs waiting for suitable supply |
| quarantined_jobs | Failed matching jobs for READY orders requiring investigation |
| oldest_queued_ready_seconds | Age since the oldest actively queued order became ready; zero when the queue is empty |

The default scope is regular accounts. Use `scope=demo` or `scope=evaluation` only when the corresponding service setting is enabled. Scopes never mix. Only an enabled, persistent administrator can read this endpoint, and results never contain names, order IDs or coordinates.

## Behavior under load

The API uses a single read-only database snapshot, with a 500 ms statement deadline and a two-second request deadline for the database operation. One snapshot at a time per API process is allowed; concurrent attempts get HTTP 429. Database errors or timeouts return 503. Poll no more frequently than every ten seconds. It adds no query, timer, migration, or external request to matching, location ingestion or order transitions.

The numbers indicate current state, not historical throughput or a promise that a rider is close enough for every waiting order. Use the metrics and performance tools for latency measurements. Backend CI exercises permissions, scope isolation, GPS expiry, reservation transitions, delayed work, quarantine and recovery.
