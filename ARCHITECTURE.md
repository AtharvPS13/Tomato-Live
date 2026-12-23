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

## Tracking

Each API process uses one dedicated PostgreSQL LISTEN connection. Triggers
publish an order ID on commit for a milestone or an assigned rider's fix.
The API registers a watcher before reading its first snapshot. It batches
up to 100 reads per query and verifies the active customer and ownership
on each read. Waiting streams hold no database connections.

Snapshots and history reads have separate queues and database queries.
A dedicated two-connection pool isolates both readers from API writes.
Each queue holds at most 512 requests. A lock wait times out after 250 ms,
a statement after one second and a batch after 1.5 seconds including pool
checkout. Each caller has a two-second limit including queue time. Token
expiry can end a stream sooner without cancelling another subscriber's read.
An established stream retries a failed read after 100 ms and 250 ms, using
the last delivered version. Each retry checks ownership again.

Each watcher has one wake flag. The API handling the stream fetches the
latest position and replays durable milestones from the order version.
A three-second check catches missed notifications and stale locations.
Slow writes time out after five seconds. Clients resume with Last-Event-ID.

Under the rider location row lock, the database allows 100 metres of
position error plus travel at 120 km/h since the last trusted fix.
A larger jump needs a second reading 2 to 15 seconds later within the
same distance allowance from that candidate. A held update consumes the
sequence number without changing the published revision or waking streams.

The order_tracking view exposes a fresh position only for assigned orders.
The initial delivery target is saved at assignment. Estimates use spherical
distance with a 1.25 route factor and start at 20 km/h. A speed sample
between 3 and 60 km/h over 2 to 30 seconds has a 25% weight. A gap of
60 seconds resets that estimate. The calculation has no traffic feed.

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

## Customer support

The API scopes each read to an enabled customer, evaluation policy and
owned order. One statement reads the tracking view, active match job and
expired offer count at database time. No support request uses the SSE pool.
The original estimate at assignment is the delivery target. A forecast
indicates risk only if it slips even after allowing for minute rounding.

Gemini receives a canonical question. It must select the corresponding
argument-free tool, `get_order_snapshot` or `explain_delay`. The server
reads fresh data, returns only status, relative timing and evidence fields
to the model, then checks authorization and reads again after the final
response. The model may order the status and ETA sentences. The server
writes every sentence. No database connection spans a provider wait.

Each process limits support to four concurrent model exchanges. Each
exchange allows two calls in a shared three-second window bounded by token
expiry. Excess requests and provider failures use the same local tools.
Internal metrics count successful exchanges by tool, fallbacks by reason
and observed delay codes without order or customer labels.

## Optional request limits

With `ENABLE_RATE_LIMITS=true`, the API debits a login bucket before the
account lookup and Argon2 verification. Caddy overwrites X-Tomato-Client-IP
with its socket peer. Compose disables Uvicorn forwarding and configures
`LOGIN_PROXY=proxy`. The API checks that name against the TCP peer on each
login, so a recreated proxy need not keep its old address. Unrecognized
peers, malformed addresses and failed DNS lookups use the socket address.
Behind another NAT or gateway, clients sharing an address share a budget.

Support debits a separate customer-ID bucket after verifying ownership and
question type, before either the local answer or the provider exchange. The
four provider slots remain independent. Only successful debits refresh the
idle timer. Each table retains at most 4,096 identities. On access it forgets
idle entries after one full refill window. At capacity a new identity must
retry when the oldest entry can expire. The counters use monotonic time, live
in one API process and reset on restart. Replicas would need shared counters.

## Optional two-drop routes

`ENABLE_ROUTE_BATCHING` enables a read-only lateral join on the API. The
rider view, tracking batch and support query use the same route calculation.
A third active assignment disqualifies the pair. Offers still awaiting a
decision do not count. Both acceptances must precede either pickup, and
both restaurant IDs and pickup points must agree.

The planner compares the two outbound paths using three spherical PostGIS
distances. It requires at least 10% savings against separate outbound trips
and at most three extra minutes per customer, including a minute at the
first stop. It ranks feasible paths by metres, maximum delay and first order
ID. Planning uses the fixed 1.25 factor and 20 km/h. A moving GPS fix can
change the forecast without reversing the stops.

Until both pickups, the forecast includes the approach and one two-minute
handoff. Then it starts at the current rider fix. A second drop includes
the first drop and its service minute. Live speed and GPS freshness still
apply. Tracking and support select only the customer's own ETA. The stored
delivery target stays unchanged. An ETA change wakes the output on the
next read, including the three-second fallback when only a companion
changed. It adds no history entry or SSE cursor. With the switch off the
queries omit the route join entirely.
