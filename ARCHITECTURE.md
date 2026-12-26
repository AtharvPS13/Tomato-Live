# Tomato Live | Architecture

[Project README](README.md) · [API guide](API_GUIDE.md) · [Deployment](deploy/README.md) · [AI usage](AI_USAGE.md)

The central problem is coordinating a paid order with a rider who has available capacity. Matching must happen outside the HTTP request, and concurrent workers must agree on the same committed assignment. The design uses PostgreSQL as the authority for queues, orders and reservations, with PostGIS for nearby rider search.

## Contents

1. [System overview](#1-system-overview)
2. [Domain and data model](#2-domain-and-data-model)
3. [Order lifecycle and payment](#3-order-lifecycle-and-payment)
4. [Rider dispatch](#4-rider-dispatch)
5. [GPS ingestion and live tracking](#5-gps-ingestion-and-live-tracking)
6. [Grounded AI support](#6-grounded-ai-support)
7. [Overload and bonus features](#7-overload-and-bonus-features)
8. [Deployment and security](#8-deployment-and-security)
9. [Engineering trade-offs and limits](#9-engineering-trade-offs-and-limits)
10. [Verification](#10-verification) · [Final load test](#final-load-test)

## 1. System overview

```mermaid
flowchart TD
    Customer["Customer"] --> Web["React / TypeScript"]
    Kitchen["Restaurant"] --> Web
    Rider["Rider"] --> Web
    Web -->|HTTPS and SSE| Proxy["Caddy"]
    Judge["Evaluator / mock payment sender"] -->|HTTPS| Proxy
    subgraph Backend["Render backend container"]
        Proxy --> API["FastAPI"]
        Worker["Async dispatch worker"]
    end
    subgraph Storage["Supabase PostgreSQL"]
        DB[("Orders, queue, slots and GPS")]
        Spatial["PostGIS"]
        DB --- Spatial
    end
    API -->|Reads and writes| DB
    Worker -->|Jobs and reservations| DB
    DB -.->|LISTEN / NOTIFY| API
    DB -.->|Wakeup hints| Worker
    API -.->|Optional support calls| Gemini["Gemini"]
```

Solid arrows indicate data access or an HTTP call. Dashed arrows indicate notification hints or optional interactions. The web client is optional and hosted separately. Both backend processes use the same Python image, while the database remains independent. Local Compose runs the same responsibilities as separate containers.

| Module | Responsibilities |
| --- | --- |
| [api.py](tomato/api.py), [auth.py](tomato/auth.py), [accounts.py](tomato/accounts.py) | HTTP contracts, authenticated roles and ownership |
| [orders.py](tomato/orders.py), [payments.py](tomato/payments.py) | Idempotent checkout, verified payment and order transitions |
| [riders.py](tomato/riders.py) | Location validation and write batching |
| [worker.py](tomato/worker.py), [dispatch.py](tomato/dispatch.py) | Queue claiming, slot matching, timeout handling and supply wakeups |
| [tracking.py](tomato/tracking.py), [tracking_hub.py](tomato/tracking_hub.py) | Live snapshots, durable event replay and ETA |
| [support.py](tomato/support.py), [support_model.py](tomato/support_model.py) | Owned order tools, delay classification and bounded model calls |

### Requirements and invariants

- A paid order can be dispatched only after it reaches READY. The HTTP request records work and returns after commit.
- At most one live offer per order and one live offer per physical rider slot. Pending offers count toward capacity.
- An offer expires after 30 seconds. A rider with no trusted fix in the last 60 seconds is offline for matching.
- A customer's stream and support answer expose only authorized data. Ineligible or unassigned riders cannot see foreign orders.
- The paced workload is 100 riders, 300 orders in two minutes, and a READY-to-first-offer p95 below two seconds when supply is available.

## 2. Domain and data model

PostgreSQL owns the durable state. Current positions are stored separately from order progress so GPS writes do not repeatedly update the same order row.

```mermaid
erDiagram
    ACTORS ||--o{ ORDERS : "customer or restaurant"
    ACTORS ||--o{ RIDER_SLOTS : "capacity"
    ACTORS ||--o| RIDER_LOCATIONS : "latest trusted fix"
    ACTORS ||--o| DISPATCH_WAKEUPS : "supply signal"
    ORDERS ||--o| ORDER_REQUESTS : "checkout deduplication"
    ORDERS ||--o| PAYMENT_EVENTS : "verified receipt"
    ORDERS ||--o{ ORDER_EVENTS : "versioned progress"
    ORDERS ||--o| DISPATCH_JOBS : "match job"
    ORDERS ||--o{ OFFERS : "attempt history"
    RIDER_SLOTS ||--o{ OFFERS : "reservation history"
```

| Relation | Important data and constraints |
| --- | --- |
| `actors` | UUID, role, enabled state, scope, restaurant pickup and rider capacity |
| `orders` | Customer, restaurant, pickup, drop-off, total, payment status, lifecycle, version and saved ETA target |
| `order_requests` | Primary key of customer and idempotency key; stores the input digest and original response |
| `payment_events` | Unique provider event ID and unique order ID; amount, body digest, receipt outcome |
| `rider_slots` | Composite key of rider ID and slot number; the maximum number of concurrently occupied slots |
| `rider_locations` | One row per rider; indexed geography, server timestamp, revision and speed estimate |
| `offers` | Order, rider, slot, state, attempt round, offer deadline and release time; history retained |
| `dispatch_jobs` | Durable due work; partial unique index on live match jobs for a given order |
| `dispatch_wakeups` | One coalesced availability signal per rider |
| `order_events` | Primary key of order and version; timestamps, event kind and actor |

Key schema: [orders and reservations](migrations/versions/0004_orders.py), [payments](migrations/versions/0005_payment_events.py), [locations](migrations/versions/0006_rider_locations.py), [wakeups](migrations/versions/0007_dispatch.py). The tracking view joins the current assignment and current GPS fix.

## 3. Order lifecycle and payment

Payment and order status are separate. A successful mock payment marks the order paid; the kitchen still needs to accept it.

```mermaid
stateDiagram-v2
    [*] --> PLACED
    PLACED --> ACCEPTED: Kitchen / paid only
    ACCEPTED --> READY: Kitchen / queue job
    READY --> PICKED_UP: Assigned rider
    PICKED_UP --> DELIVERED: Assigned rider / release slot
    PLACED --> CANCELLED: Authorized cancellation
    ACCEPTED --> CANCELLED: Kitchen or admin
    READY --> CANCELLED: Kitchen or admin
    DELIVERED --> [*]
    CANCELLED --> [*]
```

The same customer and idempotency key return the stored creation response when the input digest matches. Changed input produces HTTP 409. Switching to READY writes the queue job in the same transaction as the order. Invalid transitions and wrong actors cannot bypass the transition function.

The payment sender computes HMAC-SHA256 over the timestamp, a dot, and the original request bytes. The API verifies the signature and freshness of the timestamp, validates the amount against the order, and records one receipt under unique database constraints. A duplicate or conflicting confirmation cannot charge or accept the order twice. A late payment for a cancelled order is marked for reconciliation. The storefront's one-tap demo confirmation is limited to synthetic demo accounts.

Relevant implementation: [transition and offer resolution](migrations/versions/0013_order_transition.py), [payment handler](tomato/payments.py), [idempotency examples](API_GUIDE.md#orders).

## 4. Rider dispatch

A READY order enters the queue. Two matching loops claim due jobs with `FOR UPDATE SKIP LOCKED`, so competitors can process other jobs instead of blocking behind one claimed row.

```mermaid
sequenceDiagram
    participant K as Kitchen
    participant A as Order API
    participant D as PostgreSQL
    participant W as Worker
    participant R as Rider
    K->>A: Mark paid order READY
    A->>D: Update state and insert job
    D-->>A: Commit
    A-->>K: Updated order
    W->>D: Claim due job, skip locked
    W->>D: Lock order and rank eligible riders
    W->>D: Lock rider, recheck best slot
    alt Candidate remains valid
        W->>D: Insert PENDING offer and commit
        R->>A: Poll own offers
        A-->>R: Offer ID and order ID
        R->>A: Accept offer
        A->>D: Lock order, rider, offer
        alt Within deadline and eligible
            D-->>A: ASSIGNED
            A-->>R: Confirmed
        else Deadline or eligibility lost
            D-->>A: Release or resolve offer
            A-->>R: 409 conflict
        end
    else Candidate changed or no supply
        W->>D: Retry lookup or defer job
    end
```

### Selecting a rider

1. Restrict to enabled riders in the same evaluation and demo scope as the kitchen. Only fixes newer than 60 seconds qualify.
2. Use PostGIS `ST_DWithin` against the 3 km pickup radius. Check at least one unoccupied rider slot.
3. Prioritize riders not yet tried in the current round, then spherical distance, then rider ID. Once cooling down is complete, previously tried riders may be eligible again.
4. Lock the winning rider and repeat the lookup on a fresh snapshot. A changed rider or slot rolls back the candidate savepoint before retrying. Commit the offer, event and queue changes together.

The complete reservation function is [reserve_dispatch](migrations/versions/0008_reserve.py); the scope-aware nearest-slot function is updated in [0014_storefront.py](migrations/versions/0014_storefront.py).

### Optional pickup-time ranking

Migration `0015` reuses the trusted GPS speed calculation. Two consecutive movements between 3 and 20 km/h over intervals of 2 to 30 seconds establish a slowdown signal. Use the faster sample with a 10 km/h floor. Accepted out-of-range samples reset it; unconfirmed jumps preserve the existing deadline. The signal expires after 30 seconds, before the 60-second offline cutoff.

With `ENABLE_PICKUP_ETA=true`, for distance d in metres the baseline is d × 4.5 / 20 seconds. A qualifying rider receives score max(baseline, d × 4.5 / effective speed − 15). Lower scores win, then shorter distance and rider ID. Untried eligible riders still take priority. Higher speeds never earn a boost. The same transaction-local flag applies to both ranking passes under the existing locks. There are no network calls or extra database round trips.

See [0015_pickup_eta.py](migrations/versions/0015_pickup_eta.py) and [ranking tests](tests/test_pickup_eta.py).

### Fleet traffic

A rider with a new GPS track may already be in slow traffic. The fleet policy uses nearby riders to estimate this delay. It requires [migration 0016](migrations/versions/0016_fleet_traffic.py) and `ENABLE_FLEET_TRAFFIC=true` on both API and worker. It includes the individual pickup-time policy and takes precedence over its toggle.

| Step | Decision |
| --- | --- |
| Observe | Use one trusted fix per enabled rider, under 30 seconds old. Ignore unresolved jumps and separate evaluation, demo and regular fleets. |
| Aggregate | Group fixes by six-character geohash. Require four riders with sustained slow movement and a strict majority of fresh riders in that cell. Unknown and normal movement count at 20 km/h in the median. |
| Rank | Use the slower of individual and cell speed for up to the first 600 m, then individual speed. Preserve the 15-second margin, capacity, radius, retry priority and locked recheck. |
| Update arrival | Tracking and support add the same rounded delay for the approach to the next stop. Existing detours and dwell times remain intact. The display explains a positive adjustment. |
| Fall back | A sparse or expired cell adds zero delay. Individual pickup ranking still applies. Stale rider GPS hides ETA. |

A rider 1.11 km away at 20 km/h has a baseline of about 250 seconds. A local median of 10 km/h adds 135 seconds over the first 600 m. After the 15-second margin the score is about 370 seconds. A rider 1.50 km away in clear conditions scores about 338 seconds and gets the offer first.

The worker computes cell speeds once per ranking pass from current PostGIS rows. No new network calls or GPS history are needed. The live ETA can change while the saved assignment target stays fixed. Cell boundaries, travel direction and road closures limit this estimate. The web demo uses simulated movement.

### Why double assignment is prevented

| Guard | Protection |
| --- | --- |
| Queue lock | A worker owns one claimed job; another matching loop skips it. |
| Order lock | Accept, cancel and rematch cannot change the same order independently. |
| Rider lock and second ranking | Capacity and the candidate are checked after the lock is acquired. |
| Two partial unique indexes | One live offer per order, and one per rider slot, enforced by the database even if application logic races. |
| Shared lock sequence | Acceptance and expiry lock order, rider, then offer. |

Both PENDING and ASSIGNED offers consume the same physical slot. If the rider has two slots, the rider can hold two live offers in total. Database clock time is checked **after** acquiring locks, so an acceptance delayed until after expiry cannot succeed. Duplicate acceptance of the same still-assigned offer returns the original IDs. The slot stays occupied through pickup and is freed by delivery, permissible cancellation or revocation.

## 5. GPS ingestion and live tracking

```mermaid
flowchart TD
    GPS["Rider fix every 5 seconds"] --> Validate["Authenticate and validate"]
    Validate --> Batch["Coalesce distinct rider writes"]
    Batch --> Screen{"Trusted fix?"}
    Screen -->|Yes| Current["Replace latest position"]
    Screen -->|Suspect jump| Hold["Hold candidate for confirmation"]
    Hold -->|Second consistent fix| Current
    Current --> DB[("Location row + revision")]
    DB -->|Committed hint| Hub["Tracking hub"]
    DB -->|Indexed spatial read| Worker["Dispatch worker"]
    Hub -->|Owned snapshot and ETA| SSE["Customer SSE"]
```

For 100 riders with five-second updates, the average is 20 fixes per second. Synchronized pings can arrive as bursts. The API coalesces distinct rider fixes, allows up to two GPS batches concurrently, and acknowledges after commit. The geography index narrows pickup-radius queries. Normal movement replaces current state without retaining location history.

The location guard uses an allowance of 100 metres plus travel at up to 120 km/h since the last trusted fix. A jump beyond that needs a consistent confirmation 2 to 15 seconds later. Held fixes retain the old trusted timestamp and revision, so they cannot keep an otherwise offline rider eligible.

### SSE delivery and reconnect

The tracking hub subscribes to committed PostgreSQL notifications, registers a watcher before the initial read, and fetches authorized snapshots in batches of up to 100. Subscribers wait without holding database connections. Each watcher coalesces wakeups; order milestones are durable in `order_events`, and GPS has a separate revision. Reconnection uses `Last-Event-ID` to recover milestones. A three-second fallback catches missed notifications and stale locations.

At 60 seconds without a trusted fix, the snapshot marks GPS stale and suppresses coordinates and the ETA. Delivery and cancellation stop live location exposure. An existing accepted assignment remains assigned if GPS goes offline.

### ETA

The saved target at assignment uses a spherical distance estimate with a 1.25 route factor and an initial reference speed of 20 km/h. Moving samples between 3 and 60 km/h over 2 to 30 seconds receive a 25% weight in the smoothed speed. A 60-second gap clears the estimate. Before pickup the remaining distance includes both legs and a handoff allowance; after pickup only the remaining delivery leg applies. This is a geographic estimate without a live road-traffic feed.

See [GPS validation](migrations/versions/0010_location_guard.py), [tracking schema](migrations/versions/0009_tracking.py) and [SSE contract](API_GUIDE.md#live-tracking).

## 6. Grounded AI support

```mermaid
flowchart TD
    Q["Where is my order? / Why is it late?"] --> Own{"Authorized order?"}
    Own -->|No| Deny["403"]
    Own -->|Yes| Tool["get_order_snapshot / explain_delay"]
    Tool --> Read[("Order, tracking and dispatch evidence")]
    Tool -.->|When configured| Gemini["Gemini tool selection"]
    Gemini -.->|Validated response| Tool
    Read --> Render["Server renders grounded answer"]
    Render --> Result["Status, ETA, delay code"]
```

The tool reads current committed data scoped to an enabled customer and the customer's own order. The model receives a canonical question and limited evidence fields. A model response must match the supported tool and is checked against a fresh authorized read. The backend constructs the sentences from verified facts, so arbitrary model text cannot invent a status.

Provider exchanges are bounded to four concurrent requests and a shared three-second window per exchange. No database connection waits on a model call. Missing keys, timeouts or invalid tool calls fall back to the local tools. Operational delay counters distinguish stale location, unavailable riders, expired offers and unknown causes without exposing customer identifiers.

[Support implementation](tomato/support.py) · [model adapter](tomato/support_model.py) · [support tests](tests/test_support.py)

## 7. Overload and bonus features

When there is insufficient supply, jobs remain READY and back off across 0.5 to 1.5, 1 to 3 and 3 to 5 second windows. A rider returning online or releasing a slot creates a coalesced availability hint. Maintenance advances at most 20 distinct waiting jobs per pass, bounded by the free slots it observes. Matching always rechecks eligibility.

| Failure | Recovery |
| --- | --- |
| Worker stops mid-claim | Database transaction rolls back; job stays durable. |
| Lock timeout or competing change | Retry with bounded backoff without consuming the technical fault budget. |
| Handler failure | Roll back the savepoint, keep the claim, record the attempt; quarantine after five failures. |
| Missing job | Periodic reconciliation checks READY orders without a job or live offer every 15 seconds. |
| Lost notification | Idle-aware worker rescans within one second or falls back to polling; SSE rereads within three seconds. |

### Bonus policies

- **Surge-aware wakeups.** With `ENABLE_SURGE_WAKEUPS`, scan a bounded sample of reachable waiting jobs. Advance older jobs first, then those with fewer rider alternatives and higher local pressure. Consume at most the observed free-slot allowance. A 50 ms optional query budget allows fallback to ordinary wakeups. No change to final reservation or prices.
- **Two-order routes.** With `ENABLE_ROUTE_BATCHING`, suggest a compatible route for two accepted orders sharing the same pickup and restaurant before either pickup. Require at least 10% modeled distance savings and at most three extra minutes per customer. Keep each customer's tracking and ETA private. It is a read-only guide over existing assignments.
- **Rate limits.** With `ENABLE_RATE_LIMITS`, bound login attempts per peer (public demo aliases have separate buckets) and support queries per verified customer. Return 429 and a retry hint. Separate budgets leave GPS, orders, payment and offer acceptance outside these optional limits. In-memory counters reset on restart and need a shared implementation before API replication.

### Private delivery confirmation

When `ENABLE_HANDOFF_CODE=true`, the customer can retrieve a private ten-character code only after pickup. The code is derived from a domain-separated HMAC of the order ID, is never stored or included in tracking, and expires with the eligible order state. The assigned rider supplies it in the DELIVERED transition. An invalid code cannot mutate an order; the existing transactional function still checks ownership and state and releases the slot exactly once. This adds no matching or GPS work. See [delivery confirmation](docs/DELIVERY_CONFIRMATION.md).

### Dispatch health

An enabled persistent administrator can request `GET /api/admin/dispatch-health` for one regular, demo or evaluation scope. A read-only snapshot counts online and offline riders, real slot availability, pending/assigned offers and queued/quarantined jobs without exposing order identifiers or coordinates. One snapshot per API process can run at a time, with a 500 ms statement deadline and a two-second database-operation budget. Matching never waits for this report. See [operator API](docs/DISPATCH_HEALTH.md).

## 8. Deployment and security

The [deployment guide](deploy/README.md) specifies the release image, database migration, connection settings and rollback. The public web client is hosted on Cloudflare Workers; Caddy is the only public listener in the Render backend container. Use the Supabase session endpoint over verified TLS for transactional access and LISTEN subscriptions.

Apply migrations on a trusted runner with an administrative identity before promoting a new runtime image. Schema 0015 adds the GPS-derived pickup speed columns and replaces the slot-ranking function; the runner checks the existing revision and encrypts a backup before applying it. The API and worker use a restricted application role. No database credentials, JWT signing keys or payment secrets are shipped to the browser. The evaluator hook and demo store are opt-in and isolated by actor scope. The liveness route stays cheap; readiness checks dependencies and, in the supervised release, worker progress.

### Resource boundaries

| Resource | Bound |
| --- | --- |
| General API database transactions | Four connections |
| Single-statement command pool | Six connections |
| Tracking readers | Dedicated two-connection pool, bounded snapshot/history requests |
| Worker | Four database connections across matching, sweep and maintenance, plus optional notification listener |
| Model support | Four model exchanges; time-bounded fallback |

The API limits tracking lock waits and statement time, times out slow writes and checks token expiry. The separate read pool prevents a tracking burst from consuming every write connection. Production observability can collect internal metrics, queue age, resource usage and fallback counts without exposing the metrics route publicly.

## 9. Engineering trade-offs and limits

| Decision | Rationale and trade-off |
| --- | --- |
| Postgres queue and PostGIS | One transaction boundary simplifies dispatch correctness and durable retries. GPS and matching share database resources, so indexes, short transactions and connection limits matter. |
| No separate Redis or message broker | Reduces hosting requirements and avoids coordinating two sources of truth for capacity. At much greater scale, measure contention before introducing a separate location cache or broker. |
| Nearest-rider distance | Fast and reproducible without paid routing calls. It cannot predict traffic or road restrictions; the ETA is an estimate. |
| Physical slots | Enforces capacity in the database. An unaccepted offer temporarily occupies a slot until its expiry. |
| SSE and notifications | Efficient for one-way tracking and durable milestone replay. Intermediate GPS fixes may be coalesced and connections require limits. |
| Single supervised backend container | Keeps deployment affordable and simple for a standalone evaluation. The API and worker can run separately as load grows; the free deployment is not a multi-region availability guarantee. |

At the stated workload, mean order arrival during the paced run is 2.5 orders per second and average GPS ingestion is 20 fixes per second. These are calculations from the evaluation profile, not the claimed capacity of the city-wide system. A larger rollout would require hosted measurements, database load analysis, and possible independent geographic and worker scaling.

## 10. Verification

- [Dispatch races](tests/test_dispatch.py) test simultaneous acceptance, expired offers, lock waits, rechecking a changed rider and recovery after worker failure.
- [Reservation audit](tests/reservations.py) checks capacity and historical overlap independently of the final order count.
- [Load driver](tests/dispatch_load.py) exercises 200 or 300 orders with 100 moving riders and one SSE observer per ten orders. Paced and saturation results are separated.
- [Backend CI](https://github.com/AtharvPS13/Tomato-Live/actions/workflows/ci.yml) and [release rehearsal](.github/workflows/rehearsal.yml) provide repeatable evidence.

### Judging on a shared synthetic host

The API and worker read `ENABLE_EVAL` and `ENABLE_JUDGING`. Only the API receives payment keys. Actors belong to regular, demo or evaluation accounts in PostgreSQL. Client payloads never select the scope. All evaluation batches share a synthetic fleet, so use a fresh database for repeatable load measurements.

1. Order creation joins the customer and kitchen on both scope flags. A cross-scope pair cannot claim an idempotency key.
2. The webhook checks the signature over the timestamp and raw bytes. The key selects the allowed order scope. The database locks only an order in that scope. Evaluation event IDs have a separate replay namespace.
3. The worker claims a job with `FOR UPDATE SKIP LOCKED`. For an evaluation kitchen it selects distance ranking within that transaction, including the post-lock recheck. Traffic ranking remains available for demo jobs. Capacity reservations and the 30-second deadline use the same database functions.
4. An assigned evaluation rider may complete pickup and delivery without the extra code. The backend verifies the assignment and stage and the atomic transition checks them again. Demo orders still use the configured handoff policy.
5. Surge wakeups change when a waiting job is reconsidered. Batching suggests a route for two accepted orders. Neither feature adds a slot or changes who can accept an offer.

The [submission rehearsal](deploy/qualify.sh) runs the 200-order and 300-order profiles in separate environments. Each uses a fresh evaluator key, a real demo store and 100 synthetic riders. The HTTP receipt clock includes polling. A database query tells the simulator which riders to poll, so this is a controlled HTTP benchmark. The historical traffic run below also exercised the optional handoff and traffic ranking paths.

### Final load test

[GitHub Actions](https://github.com/AtharvPS13/Tomato-Live/actions/runs/51913109956) used separate disposable PostGIS databases for each run. The release container shared 0.1 vCPU and 512 MiB across Caddy, the API and the worker. View the [job log](https://github.com/AtharvPS13/Tomato-Live/actions/runs/51913109956/job/160503249614) for individual reservation audits.

| Profile | Time from READY to | p95 | p99 | Max | ≥ 2 s |
| --- | --- | ---: | ---: | ---: | ---: |
| G2 (200) | Stored offer | 0.101 s | 0.105 s | 0.207 s | 0 |
| G2 (200) | Rider receipt | 1.007 s | 1.887 s | 2.211 s | 2 |
| Judging (300) | Stored offer | 0.101 s | 0.200 s | 0.306 s | 0 |
| Judging (300) | Rider receipt | 0.887 s | 1.513 s | 1.783 s | 0 |
| Traffic and handoff (300) | Stored offer | 0.106 s | 0.130 s | 0.316 s | 0 |
| Traffic and handoff (300) | Rider receipt | 1.110 s | 1.883 s | 2.083 s | 2 |

All 800 paid orders completed. The audit found no overlapping reservations, double assignments, invalid slots, unpaid offers, late accepts or live slots left after the runs. All 80 streams reached delivery with zero resets or premature closes. GPS writes met every five-second batch deadline.

The judging benchmark created 300 orders over 119.54 seconds. All were ready by 119.55 seconds, and the last delivery completed by 120.8 seconds. The simulator observed 56 compatible two-order routes in this run. The traffic and handoff profile separately exercised 300 private pin reads, 300 customer codes and 12 successful admin snapshots.

**How to read the timings** · The database measures the first stored offer from the committed READY timestamp. Rider receipt also includes polling and HTTP time. Both p95 values must remain below two seconds. The maximum column includes outliers.

**Deployed verification** · The [hosted check](https://github.com/AtharvPS13/Tomato-Live/actions/runs/51914701934) on [9db208b](https://github.com/AtharvPS13/Tomato-Live/commit/9db208b5092ee2685483a611c282adcd60f6da6b) measured 0.515 seconds from starting a READY request to receiving the corresponding rider offer. It used the public Render API and no database credentials. This single sample includes network transit and cannot establish a hosted p95.

### Earlier traffic benchmark

The [traffic rehearsal](https://github.com/AtharvPS13/Tomato-Live/actions/runs/51829970553) passed on the [tested commit](https://github.com/AtharvPS13/Tomato-Live/commit/79120857f81801aa6d380cc72deeb768e81d9f8d) before PR #42 merged. The [job log](https://github.com/AtharvPS13/Tomato-Live/actions/runs/51829970553/job/160236536037) records resource limits, enabled flags and reservation audits. A fresh database used schema 0016.

The simulator scheduled an order every 400 ms for 120 seconds, with 100 riders, two slots each and GPS updates every five seconds. Half followed slower trajectories. All 300 paid orders completed in 119.9 seconds, including private pin reads and delivery confirmation after pickup.

| Interval | p95 | p99 | Maximum | At or above 2 s |
| --- | ---: | ---: | ---: | ---: |
| READY to first stored offer | **105 ms** | 205 ms | 414 ms | 0 / 300 |
| READY to rider HTTP receipt | **1.186 s** | 1.704 s | 2.209 s | 2 / 300 |
| First offer to rider HTTP receipt | 1.100 s | Unrecorded | Unrecorded | Unrecorded |
| First offer to poll start | 902 ms | Unrecorded | Unrecorded | Unrecorded |
| Inbox HTTP request | 202 ms | Unrecorded | Unrecorded | Unrecorded |

The earlier benchmark used the first row for the two-second gate. The audit subtracts `orders.ready_at` from the earliest `offers.offered_at` using the database clock. Rider receipt includes the simulator's polling wait and authenticated HTTP read. A read-only database query identifies riders to poll. Percentiles of distinct intervals cannot be added.

| Check | Observed result |
| --- | --- |
| Reservation history | 300 completed; zero live slots, order or slot overlaps, double assignments, invalid slots, late accepts, unpaid offers or unpaid accepts |
| GPS and fleet traffic | 2,400 timed writes; longest batch 2.397 s; zero missed deadlines; 50 qualified riders and four active slowdown cells at finish |
| Live tracking | 30 / 30 SSE streams reached delivery; zero resets and early closes |
| Parcel privacy and handoff | 300 private pin reads after pickup; 300 confirmed deliveries |
| Two-order routes | 107 pair checks; 78 suggestions; 158.2 km of modeled savings across suggestions |
| Support rate limits | Six bursts of 20 requests; 21 successful responses and 99 expected HTTP 429 responses |
| Admin diagnostics | 12 successful snapshots; zero HTTP failures |
| Runtime | Zero out-of-memory kills, child restarts, listener failures, tracking failures or surge fallbacks |

The API, worker and Caddy shared 0.1 vCPU and 512 MiB. PostgreSQL 17 / PostGIS ran separately. Idle and surge wakeups, rate limits, route batching, GPS pickup ranking, fleet traffic and private delivery confirmation were active. Support used deterministic local responses without Gemini calls. Route savings are estimates. The paced workload does not establish saturation capacity, real traffic accuracy, or hosted Render-to-Supabase latency.

#### Comparison with earlier releases

| Run | Stored offer p95 | Stored offer p99 | Stored offer max | Rider receipt p95 |
| --- | ---: | ---: | ---: | ---: |
| [Pre-traffic qualification](https://github.com/AtharvPS13/Tomato-Live/actions/runs/51823760359), schema 0015 | 99 ms | 105 ms | 199 ms | 690 ms |
| [Initial traffic trial](https://github.com/AtharvPS13/Tomato-Live/actions/runs/51828909005), schema 0016 | 209 ms | 407 ms | 705 ms | 1.803 s |
| [Final traffic rehearsal](https://github.com/AtharvPS13/Tomato-Live/actions/runs/51829970553), schema 0016 | 105 ms | 205 ms | 414 ms | 1.186 s |

The initial traffic trial delivered all orders before its final SQL verification failed. The final rehearsal fixed that verification and consolidated rider pin and route authorization with their data reads in one statement each. Against the initial traffic trial, rider receipt p95 improved by 34.2% and stored-offer p95 by 49.8%. The pre-traffic trial did not have the extra private-pin reads or fleet traffic calculations. Each number represents a single run under the stated workload.

**Reproduce the run.** Open [Release rehearsal](https://github.com/AtharvPS13/Tomato-Live/actions/workflows/rehearsal.yml), select the appropriate branch and choose the `traffic` profile. See the [runner](deploy/qualify.sh) and [load driver](tests/dispatch_load.py). All testing uses isolated fixtures.

### Parcel privacy

| Stage | What the rider can access |
| --- | --- |
| Pending offer | Offer ID and order ID |
| Accepted | Matching parcel label, restaurant and optional stop order with detour estimates |
| Picked up | The fixed checkout pin for that parcel on explicit request |
| Released, cancelled or delivered | No further pin reads |

The [pin query](tomato/riders.py) checks the authenticated rider, active reservation and pickup state in one database statement. The public label derives from a random order ID and is separate from the secret delivery confirmation code. The kitchen needs the basket to prepare food. Rider ticket reads omit the basket contents. Route calculations retain both coordinates inside PostgreSQL and return guidance without customer pins. No customer phone location is requested.
