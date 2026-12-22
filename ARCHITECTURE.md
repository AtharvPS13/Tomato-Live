# Backend layout

The API and worker run the same Python image with different entry points.
Caddy forwards requests to FastAPI. PostgreSQL owns the job queue, rider slots, orders and offers.

```mermaid
flowchart LR
    Proxy[Caddy] --> API[FastAPI]
    API --> DB[(PostgreSQL + PostGIS)]
    Worker[Queue worker] --> DB
    Prometheus -->|Scrape| API
```

## Startup

Compose waits for the database and runs Alembic before starting either
process. Only the migration container uses the database administrator
account outside Postgres. The API and worker connect as the application role.

## Dispatch

A restaurant moving a paid order to READY inserts the match job in the same
transaction. Two worker loops claim due jobs with `FOR UPDATE SKIP LOCKED`,
preferring older ready orders. Each claim calls `reserve_dispatch` once in
PostgreSQL. It locks the order, ranks nearby fresh riders using PostGIS,
locks one rider and repeats the lookup with a fresh snapshot. A changed
result rolls back the candidate savepoint before another attempt. The
worker keeps the job lock so it can record backoff if reservation fails.

Pending and assigned offers hold a real slot. Partial unique indexes enforce
one live offer per order and one per slot. Acceptance, expiry and cancellation
lock the order before the rider and the exact offer. The database clock after
lock acquisition decides if a rider is still online and within the deadline.
A separate half-second sweep processes expired and offline pending offers.
An assigned rider keeps the slot through pickup.

## Overload and recovery

Supply waits retry after 0.5 to 1.5 seconds, 1 to 3 seconds, then 3 to 5
seconds. A returning rider or released slot schedules one coalesced wakeup.
Maintenance counts free slots and advances that many distinct nearby jobs,
up to 20 per batch. It skips locked jobs before applying the limit. Each
match still checks eligibility. Regular GPS pings replace a single current
fix and do not touch the dispatch queue.

SQL failures roll back to the handler savepoint. The existing job records
the retry count and is quarantined after five failures. Lock contention and
lack of riders do not use that budget. Process loss rolls back the claim.
Maintenance checks for missing jobs every 15 seconds, skips quarantined work
and warns about orders waiting longer than two minutes.

The API pool allows ten database connections, with four concurrent location
requests. Each worker process uses four connections across matching, expiry,
maintenance and health probes. Both services need `ENABLE_EVAL=true` to
dispatch synthetic orders. Normal and evaluation riders are ranked separately.
