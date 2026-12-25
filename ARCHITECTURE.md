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

The [evaluation release](deploy/README.md) places the proxy and both
application processes under a single supervisor. A trusted external runner
performs migrations. Only Caddy listens publicly. Readiness checks the
database and the oldest successful tick from the four worker loops. A
missing or stale tick makes readiness fail while liveness stays cheap.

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

With `ENABLE_IDLE_WAKEUPS` and migration 0012, one additional session
subscribes to committed dispatch changes before scanning deadlines.
Notifications contain no order data. The jobs, offers and supply tables
remain authoritative. The listener schedules the earliest deadline and
rescans within one second even if a signal is lost. Matching drains due
work, checks for stale riders continue while offers are pending, and
reconciliation remains periodic. A lost connection restores polling until
LISTEN and a new scan succeed. Disabling the flag restores continuous polling.

### Pickup time ranking

The worker sets `tomato.pickup_eta` locally in the transaction that claims a
job, together with its existing timeouts. Both reads in `reserve_dispatch`
use that setting. Untried riders keep priority. The radius, free slot, account
scope and GPS freshness checks apply before ranking. With the flag off, only
distance and rider ID break ties within a retry group.

Migration `0015` reuses the distance measured by the existing speed trigger.
It stores the latest slow sample and an effective pickup speed on the current
location row. Two consecutive trusted intervals of 2 to 30 seconds must
each show at least 3 and less than 20 km/h. Use the faster of the two speeds
with a 10 km/h floor. An accepted fix outside these bounds resets the signal.
A held jump leaves the previous reading and its deadline intact.

For distance `d` in metres, the baseline in seconds is `d * 1.25 * 3.6 / 20`.
A qualifying pair with a latest fix under 30 seconds old gets a score of
`max(baseline, d * 1.25 * 3.6 / pickup_kmh - 15)`. This absorbs the first
15 seconds of predicted delay and caps the slowdown at twice the baseline.
All others use the baseline. Lower scores win, then shorter distance and
rider ID. A fix aged 30 to 59 seconds still counts for proximity. At 60
seconds the rider is ineligible. Customer tracking keeps its own speed
smoothing and saved delivery target.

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
up to 20 per batch. It skips locked jobs before applying the limit. It
materializes the signal IDs and the ordinary retry job IDs once per pass
so a PostgreSQL rescan cannot spend the same allowance twice. Each
match still checks eligibility. Regular GPS pings replace a single current
fix and do not touch the dispatch queue.

SQL failures roll back to the handler savepoint. The existing job records
the retry count and is quarantined after five failures. Lock contention and
lack of riders do not use that budget. Process loss rolls back the claim.
Maintenance checks for missing jobs every 15 seconds, skips quarantined work
and warns about orders waiting longer than two minutes.

The API reserves four connections for general transactions and six for
single-statement commands. Up to two distinct-rider GPS batches can write
concurrently. The API acknowledges each fix only after commit. Migration
0013 moves order transitions and offer resolution into PostgreSQL functions
that run with the caller's privileges. API acceptance and worker expiry use
the same order, rider and offer lock sequence and deadline checks.

Each worker process uses four connections across matching, expiry,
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

## Optional surge-aware retries

`ENABLE_SURGE_WAKEUPS` changes worker maintenance only. When signals are due,
the worker checks up to 20 riders for free slots and fresh GPS. Each contributes
up to eight of the oldest unlocked, delayed `NO_SUPPLY` jobs in its evaluation
scope within 3 km. A bounded look at the first 64 READY orders avoids scanning
a dense hotspot repeatedly. The partial GiST index on READY pickup points
supports filling a short sample in a less busy area.

The query deduplicates jobs and counts sampled demand per pickup and scope.
For each job it considers every reachable waking rider. Local pressure is
sampled demand divided by their free slots. Older one-second bands win first.
Within a band, fewer rider alternatives win, then greater pressure, earlier
READY time and lower job ID. For otherwise equal choices the worker spends
the allowance of the rider with fewer reachable jobs first, then lower rider
ID. Each step consumes one allowance and advances one distinct job, up to 20.
Overlapping samples can yield fewer jobs than slots. The usual retry deadlines
still apply to jobs outside the sample.

The optional query runs under a 50 ms statement timeout in a savepoint. A
database error rolls back that pass and retries the original pooled wakeup
in the same transaction, preserving the probe. A broken database connection
uses the worker's existing retry path. Both policies change only the job's
`run_at` and consume signals. Neither one chooses a final rider or changes a
price, reservation, cooldown or expiry.
