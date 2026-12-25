# Tomato Live

When a kitchen marks a paid order ready, a worker offers it to the nearest eligible rider within 3 km.

Each offer holds one delivery slot for 30 seconds, even when multiple workers compete for the same rider.

Customers follow the rider’s position live and can ask about progress or delays using the same order data.

[Run locally](#run-locally) · [Architecture](ARCHITECTURE.md) · [API reference](http://localhost:8080/docs) · [Browser demo](web/README.md#try-the-complete-ordering-demo) · [Deployment](deploy/README.md) · [Load test](#dispatch-load-test)

## Try a delivery

For a [three-window ordering demo](web/README.md#try-the-complete-ordering-demo),
enable `ENABLE_DEMO_STORE` on a dedicated test instance after migration `0014`.
The default is off. Demo customers can confirm their own simulated menu payments
on screen. Normal accounts continue to require signed payment confirmations.

Follow [local setup](#run-locally) with Docker Compose. See [`.env.example`](.env.example) for all settings. Use a disposable database.
Set `ENABLE_EVAL=false` and `WEB_ORIGINS=http://localhost:5173` in `.env` along
with the demo flag. Run `docker compose up -d --build --wait`. In another terminal, use
Node 24 and run `cd web && npm ci && npm run dev`. Open [the web app](http://localhost:5173)
in three windows. These shared logins work only with the demo flag enabled.

| Window | Username | Password | What to try |
| --- | --- | --- | --- |
| Customer | `customer` | `1234` | Order from Tawa House and select **Payment done**. Keep the tracking screen open. |
| Kitchen | `restaurant` | `1234` | Accept the ticket. Wait until the rider goes online, then mark the order ready. |
| Rider | `rider` | `1234` | Go online, accept the offer within 30 seconds, confirm pickup and mark delivered. |

The demo simulates payment and rider movement. The [web guide](web/README.md) lists all
six kitchens and includes an offline replay that demonstrates signal loss.

## Feature status

These entries describe the code in this branch. Runtime switches determine what a deployment exposes.

| Requirement | Implementation | Evidence |
| --- | --- | --- |
| M1 · Access | JWT roles, actor ownership, validation and consistent errors | [Auth tests](tests/test_auth.py) |
| M2 · Orders | Idempotent creation, legal transitions and cancellation | [Order tests](tests/test_orders.py) |
| M3 · Locations | PostGIS proximity search, jump filtering and a 60-second offline threshold | [Rider tests](tests/test_riders.py) |
| M4 · Dispatch | Asynchronous matching, 30-second reservations and capacity limits | [Dispatch races](tests/test_dispatch.py) |
| M5 · Tracking | Server-sent events, reconnects, live position and ETA | [Tracking tests](tests/test_tracking.py) |
| M6 · Payments | Signed mock events, timestamp checks, amount validation and replay protection | [Payment tests](tests/test_payments.py) |
| M7 · Support | `get_order_snapshot` and `explain_delay` read the customer's order. Delay codes feed operational counters. | [Support tests](tests/test_support.py) |
| G1 · Concurrency | Integration tests exercise simultaneous accepts, expiry, lock waits and worker restarts | [Backend CI](.github/workflows/ci.yml) |
| G2 · Simulator | 100 moving riders and 300 orders over two minutes. The paced run exceeds the 200-order example. | [Simulator](tests/dispatch_load.py) |
| Bonus · Two drops | Optional guidance for compatible assignments at one kitchen | [Route tests](tests/test_routes.py) |
| Bonus · Surge | Optional prioritization of waiting jobs using nearby free capacity | [Surge tests](tests/test_surge.py) |
| Bonus · Limits | Optional login and support throttling with retry hints | [Rate limit tests](tests/test_rate_limits.py) |

### Automated evaluation

Use a separate synthetic database. Set `ENABLE_EVAL=true` for both API and worker,
keep `ENABLE_DEMO_STORE=false` and set `WEBHOOK_SECRET` to the evaluator's
specified test value in the hosting environment. Keep it out of the browser
and source control. Configure [optional features](.env.example) explicitly.
For the nearest-rider contract, keep distance ranking enabled.

1. Check [readiness](http://localhost:8080/health/ready) and [OpenAPI](http://localhost:8080/docs). Create identities with [`POST /api/eval/actors`](#evaluation-actors). Use each actor's own bearer token.
2. [Create an order](#orders) with `Idempotency-Key`, sign the payment event and advance the restaurant ticket to `ACCEPTED`, then `READY`. Send rider [location updates](#rider-location) every five seconds.
3. Poll [`GET /api/riders/{id}/offers`](#dispatch) and accept as the offered rider. Follow [the stream](#live-tracking) during pickup and delivery. Compare [support answers](#order-support) with `GET /api/orders/{id}`.
4. Run [the integration suite](#development) and [paced and saturation profiles](#dispatch-load-test) on fresh test stacks. Measure READY to first offer separately from time waiting for the rider to accept.

## AI usage log

| Work | Assistance and checks |
| --- | --- |
| Planning | I set the feature priorities, the two-second dispatch target and the hosting budget. I used ChatGPT and Gemini to compare dispatch and storage designs, including how to handle overload. |
| Implementation | Coding assistants helped implement backend handlers, SQL migrations, worker logic and tests. I used AI-generated plans and coding assistance for the web client and deployment setup. |
| Review | I requested reviews and fixes before merging changes. AI-assisted checks included competing accepts, expired offers, stale GPS, webhook replays and simulated load. The linked tests and GitHub Actions runs show what was exercised. |

The optional Gemini integration in [order support](#order-support) is a runtime
feature. The API verifies order ownership and builds the answer from current
records, including when the provider is unavailable.

## Run locally

Install Docker with Compose v2. Run this in Bash to generate the database
passwords and a separate JWT signing key on first setup. If you already have
a `.env`, set `JWT_SECRET` to the output of `openssl rand -hex 32` in that file.

```bash
test -e .env || (
  umask 077
  echo "POSTGRES_PASSWORD=$(openssl rand -hex 24)" > .env
  echo "POSTGRES_ADMIN_PASSWORD=$(openssl rand -hex 24)" >> .env
  echo "JWT_SECRET=$(openssl rand -hex 32)" >> .env
  echo "WEBHOOK_SECRET=$(openssl rand -hex 32)" >> .env
)
docker compose up --build -d
docker compose ps
```

Open [the API docs](http://localhost:8080/docs). Caddy listens on loopback.
The first start initializes the database volume and runs Alembic. Keep the
same database passwords when restarting with that volume.

```bash
curl http://localhost:8080/health/live
curl http://localhost:8080/health/ready
docker compose exec worker python -m tomato.worker --check
```

Readiness checks PostGIS, the queue, accounts and rider slots. The worker check
submits a probe and waits up to five seconds for another process to claim it.

For local metrics, run `docker compose --profile monitoring up -d` and open
[Prometheus](http://localhost:9090/targets). The proxy blocks `/metrics`.

Stop with `docker compose --profile monitoring down`. This preserves the database.

## Authentication

Create accounts from the server console. The command prompts for a password
of at least 12 characters. Roles are `customer`, `restaurant`, `rider` and `admin`.

```bash
docker compose exec api python -m tomato.accounts admin local-admin
docker compose exec api python -m tomato.accounts rider local-rider --capacity 2
docker compose exec api python -m tomato.accounts restaurant local-cafe --pickup 18.52 73.86
```

In [/docs](http://localhost:8080/docs), call `POST /api/auth/login` with your
`username` and `password`. Paste the returned `access_token` into **Authorize**.
Tokens last one hour. Other clients send `Authorization: Bearer <token>`.

- `GET /api/auth/me` returns your ID and role.
- `GET /api/actors/{actor_id}` allows the owner or an admin to read that identity.

Errors include `error.code`, `error.message` and `error.request_id`. Missing or
invalid credentials return 401, denied access returns 403 and invalid input
returns 422.

### Optional request limits

Set `ENABLE_RATE_LIMITS=true` and recreate the API with
`docker compose up -d --wait api`. Set it back to `false` (the default)
and repeat the command to disable limits. On a fresh local stack, try
eleven attempts from one address in less than six seconds.

```bash
for i in {1..11}; do
  curl -si http://127.0.0.1:8080/api/auth/login -H 'Content-Type: application/json' \
    -d '{"username":"absent","password":"incorrect"}'
done
```

The first ten invalid logins return 401. The next returns 429 with
`error.code=TOO_MANY_REQUESTS` and a positive `Retry-After` in whole seconds.
Login allows ten requests per IP and support allows five per customer across
orders and tokens. Each earns one request every six seconds. Restarting the
single API process clears both budgets. Keep Caddy as the direct ingress.
Other endpoints, including GPS, payments and evaluation, have no such limit.

## Evaluation actors

Only enable this on an isolated test database. Set `ENABLE_EVAL=true` in
`.env` and run `docker compose up -d api worker`. Anyone with access to the enabled
endpoint can create test actors.

```bash
curl http://localhost:8080/api/eval/actors -H 'Content-Type: application/json' \
  -d '{"riders":2,"restaurants":1,"customers":1,"near":{"lat":18.52,"lng":73.86},"rider_capacity":2}'
```

Each group accepts 0 to 1,000 actors. All start at the supplied point. Each
entry in `riders`, `restaurants` and `customers` has an `id` and a bearer `token`.
Riders also have `capacity` (1 to 20). Admins are console-only.

To disable evaluation, set `ENABLE_EVAL=false` in `.env` and run
`docker compose up -d api worker` again. A plain `docker compose restart` keeps the old
environment. With evaluation off (the default), the route returns 404, disappears
from `/docs` and the API rejects evaluation tokens.

## Orders

Use a customer token and the ID of a restaurant with a pickup location.
The mock checkout accepts a positive integer total in minor units. The API
captures the restaurant pickup and the delivery pin when the order is placed.

```bash
curl http://localhost:8080/api/orders \
  -H "Authorization: Bearer $CUSTOMER_TOKEN" \
  -H "Idempotency-Key: basket-123" -H "Content-Type: application/json" \
  -d "{\"restaurant_id\":\"$RESTAURANT_ID\",\"delivery\":{\"lat\":18.51,\"lng\":73.87},\"total\":12900}"
```

Retrying with the same customer, key and input returns the original 201
response, even after a status change. Changing the input returns 409. Use
`GET /api/orders/{id}` for the current state. The customer, restaurant,
assigned rider and admins can read it.

Send `{"status":"READY"}` or another target to `POST /api/orders/{id}/status`.
The restaurant can move a paid order from `PLACED` to `ACCEPTED`, then to
`READY`. The same transaction queues dispatch. Only the assigned rider can
mark `PICKED_UP`, then `DELIVERED`. A slot stays occupied until delivery.

To cancel, send `{"status":"CANCELLED","reason":"Restaurant closed"}`.
The customer can cancel while `PLACED`. The restaurant or an admin can
cancel until pickup. Cancellation releases any live offer and flags paid
orders for reconciliation. Payment verification and matching are separate
from the status API.

## Payment webhook

Set `WEBHOOK_SECRET` in `.env` to a separate secret shared with the sender.
Apply it with `docker compose up -d api`. Without that secret the endpoint
returns 503. Keep any evaluator signing value on the isolated test deployment.

Send `POST /api/payments/webhook` with a JSON body like this one.

```json
{
  "id": "evt_123",
  "type": "payment.succeeded",
  "data": {"order_id": "9b068e53-3a38-4898-a796-11ef6dbfedc6", "amount": 12900}
}
```

Use the order ID returned at checkout and the exact total in minor units.
Sign the Unix timestamp in seconds, a dot and the original request bytes
with HMAC-SHA256. Send `X-Signature: t=<timestamp>,v1=<hex digest>`. Sign
and send the same bytes, including any spaces or trailing newline.
The body limit is 64 KiB (65,536 bytes). Larger requests return 413.

Invalid signatures and timestamps outside `WEBHOOK_TOLERANCE_SECONDS`
(default 300 seconds in either direction) return 401. An amount mismatch,
reused event ID or second confirmation for the same order returns 409.
Success changes payment to `PAID`. The restaurant must still accept the order.
A late payment on a cancelled order goes to reconciliation and leaves it cancelled.

## Rider location

Send `POST /api/riders/{id}/location` with the rider's bearer token and
`{"lat":18.52,"lng":73.86,"sequence":42}` every five seconds. The server
returns `received_at` and `revision` after commit. The optional sequence
must increase. Older or repeated numbers return 409 without refreshing GPS.
Without a sequence, the database uses receipt order.

A normal update returns 200. A sudden jump returns 202 with the last trusted
timestamp and revision. Send a fresh reading with the next sequence number
at the usual cadence. A nearby sample 2 to 15 seconds later confirms the
move. Until then, dispatch and tracking keep the previous position and its
original freshness deadline. A normal reading near the previous position
clears the pending jump.

Evaluation riders start at `near`. A rider needs a ping less than 60 seconds
old and a free slot. Dispatch ranks enabled riders within 3,000 metres of
the pickup by spherical distance, breaking ties by rider ID.

## Dispatch

The worker reserves one slot for 30 seconds when it offers a paid, ready order.
A rider with capacity two can hold two pending or assigned orders combined.
Send these requests with the rider's own token.

- `GET /api/riders/{id}/offers` returns
  `{"offers":[{"offer_id":"…","order_id":"…"}]}` or `{"offers":[]}`.
- `POST /api/riders/{id}/offers/{offer_id}/accept` takes no body.
  It returns the offer and order IDs. Repeating a successful acceptance
  while assigned returns the same IDs. Expired or revoked offers return 409.
- Use the order status API for pickup and delivery. Delivery or cancellation
  releases the slot. Loss of GPS after acceptance keeps the assignment.

Expired or offline pending offers go back to matching. The worker tries other
eligible riders before starting another round after a five-second cooldown.
When all slots are busy, orders stay `READY` and retry with backoff.

### Optional surge-aware retries

Apply migration `0011` when updating the stack. It adds a spatial index on
READY pickup points. Set `ENABLE_SURGE_WAKEUPS=true` and recreate the worker
with `docker compose up -d --wait worker`. Set it back to `false` (the default)
and repeat the command to restore pooled wakeups. The index can stay in place.

When riders come online or release slots, the worker advances delayed jobs
that can reach that capacity. It prioritizes older orders, limited alternatives
and local demand. First offers still use the nearest eligible rider. To see
the difference, run the integration suite's `tests/test_surge.py` against a
disposable database. It compares two distant pickups with one slot each.
Use the paced and saturation profiles below to check both settings.

### Optional two-order route

Set `ENABLE_ROUTE_BATCHING=true` and run `docker compose up -d --wait api`.
Set it back to `false` and recreate the API to restore direct ETAs and
remove the route endpoint (404 by default).

```bash
curl -H "Authorization: Bearer $RIDER_TOKEN" \
  "http://127.0.0.1:8080/api/riders/$RIDER_ID/route"
```

Only that rider can read the result. Two compatible assignments at one
restaurant return a common `pickup` pin and two ordered `stops`, each with
`order_id`, `delivery` and estimated `added_minutes`. The pickup becomes
null once both orders are picked up. `outbound_metres` and `saved_metres`
compare the planned path with separate direct trips from the pickup.
For example, two stops 2 and 2.4 km away in the same direction give
about 2.4 km outbound and 2 km saved. The second stop adds one minute.

The route is guidance. Continue to pick up and deliver each order separately.
If either order ends or no pair qualifies, `stops` is empty and each active
order follows its direct estimate. The order stream and support expose only
the customer's own ETA. Route changes can refresh it without a new event ID.

## Live tracking

Only the customer who placed the order can open its event stream. Use an
HTTP client that supports bearer headers. Keep the token out of the URL.

```bash
curl -N -H "Authorization: Bearer $CUSTOMER_TOKEN" \
  "http://localhost:8080/api/orders/$ORDER_ID/track"
```

The first event contains the current order. For example, after assignment
a customer might receive the following snapshot.

```text
id: 6
event: snapshot
data: {"order_id":"86516f9b-662e-419a-aed8-240dd53514f9","status":"READY","payment_status":"PAID","version":6,"assigned":true,"location":{"lat":18.52,"lng":73.86},"location_revision":9,"location_received_at":"2026-12-22T12:00:00+00:00","gps_stale":false,"eta_minutes":8,"eta_reason":null}

```

Save the last numeric event ID. Reconnect with the same URL and add
`-H "Last-Event-ID: 6"`. The server replays missed `milestone` events
in order, then sends a fresh snapshot. Each milestone has a version, kind
and occurrence time. An invalid cursor, a history gap or more than 64 missed
events produces a `reset` containing current state. Replace local state on reset.

An `update` has the same fields as a snapshot. A GPS change advances only
`location_revision`. Pending riders stay private. After 60 seconds without
a fix, `gps_stale` becomes true and the timestamp remains available, with
null location and ETA. Delivery and cancellation clear tracking data and
close the stream. Reconnect with a fresh token after expiry. If the first
read times out, the server returns 503. An open stream retries a failed
read twice before closing. Reconnect with backoff and the last event ID.

ETA starts at assignment and includes the approach, two minutes for handoff
and travel to the delivery pin. After pickup only the last leg remains.
`eta_reason` explains a missing estimate, for example `SEARCHING_FOR_RIDER`
or `STALE_GPS`. Estimates use distance and recent rider speed.

## Order support

Call `POST /api/support/ask` with the customer's bearer token and order ID.
The supported questions are “Where is my order?” and “Why is it late?”.
Capitalization, extra spaces and trailing punctuation are optional. The
trimmed question must contain 1 to 200 characters.

```bash
curl http://localhost:8080/api/support/ask \
  -H "Authorization: Bearer $CUSTOMER_TOKEN" -H 'Content-Type: application/json' \
  -d "{\"order_id\":\"$ORDER_ID\",\"question\":\"Why is it late?\"}"
```

For example, a rider can lose GPS before the original delivery estimate.

```json
{
  "answer": "The rider has picked up your order. The rider's location is out of date, so there is no current ETA. I can't confirm a delay.",
  "status": "PICKED_UP",
  "eta_minutes": null,
  "gps_stale": true,
  "delay_code": "LOCATION_STALE",
  "delay_confirmed": null,
  "at_risk": false
}
```

A missing or foreign order returns 403. Invalid credentials return 401,
unsupported questions and malformed input return 422, and database failures
return 503. Replies use the same ETA and GPS policy as live tracking.

- A missed original delivery estimate sets `delay_confirmed` to true.
  False means the target has not been missed. Null means there is insufficient
  evidence. A later forecast alone can set `at_risk`.
- While searching, `NO_ELIGIBLE_RIDER` describes the last unsuccessful search.
  It takes priority over `OFFER_TIMEOUT`, which describes expired offers.
  After assignment, those attempts are history. `LOCATION_STALE` explains
  missing visibility and can coexist with an independently confirmed delay.
- Delivery uses the actual arrival time. Cancellation ends delay assessment.
  `UNKNOWN` means no specific cause is established. There is no prep deadline
  or traffic feed.

### Optional Gemini verification

With no key, support uses local tools. To verify the live integration on an
isolated stack, set `GEMINI_API_KEY` in `.env` and recreate the API with
`docker compose up -d --wait api`. The default `GEMINI_MODEL` is
`gemini-3.1-flash-lite`. Live requests may incur charges.

Check the following internal counters before and after asking both questions
for a known order. Each tool's success count must increase by one with no
increase in fallbacks. A missing series starts at zero.

```bash
docker compose exec -T api python -c 'from urllib.request import urlopen
for line in urlopen("http://localhost:8000/metrics"):
    if line.startswith((b"support_model_success_total", b"support_fallback_total")):
        print(line.decode().strip())'
```

## Development

Use Python 3.12 and uv for local checks.

```bash
uv sync --locked
uv run ruff format --check .
uv run ruff check .
uv run mypy
uv run python -m pytest -q
```

The local unit run can skip database tests. For the same mandatory PostGIS
suite as CI, use a disposable database with the regular worker in its default
evaluation-off mode. The checks container enables integration testing and
the race tests start their own evaluation workers.

```bash
export ENABLE_EVAL=false GEMINI_API_KEY=''
docker compose up -d --build --wait
docker compose --profile test build checks
docker compose run --rm --no-deps checks sh -ec '
  ruff format --check .
  ruff check .
  mypy
  python -m pytest -q -p tests.require_integration
'
```

The pytest plugin fails on a missing `RUN_INTEGRATION=1`, an empty integration
selection or a skipped integration case, including a skipped fixture.
`tests/test_ci.py` checks the exit codes in separate pytest processes.
The support tests stub the Gemini network call and read real orders.
Dispatch tests wait for PostgreSQL to report blocked connections before
releasing the contested row. The reservation audit checks intervals from
offer creation up to, but excluding, release. An open interval still holds
capacity.

Use `uv sync --locked --group load` to install Locust. No model key or
payment credentials are needed for startup or tests.

### Tracking through Caddy

On a disposable stack with the regular checks image built, run the following
smoke test. It checks offer ownership, paid order reads, SSE replay,
movement, keyless support, terminal privacy and delivery. It then delivers
another order with the same capacity-one rider. Use fresh actors and a
fresh database for each run.

```bash
export ENABLE_EVAL=true GEMINI_API_KEY=''
export WEBHOOK_SECRET=$(openssl rand -hex 32)
docker compose up -d --build --wait
docker compose run --rm --no-deps -e ENABLE_EVAL -e WEBHOOK_SECRET checks \
  python -m tests.tracking_proxy --url http://proxy:8080
```

## Dispatch load test

In GitHub Actions, choose **Backend → Run workflow** to run both profiles
on separate fresh runners. Pull requests and main pushes run the regular
checks automatically. The load jobs run only on manual dispatch.

For local runs, use a fresh disposable Compose project with port 8080 free.
The test simulates 100 moving riders and schedules 300 orders over two minutes.
New orders use a separate client from payment, preparation and delivery. The test records the
actual creation span, time to drain and p95 time from READY to first offer.
The paced run fails if that p95 reaches two seconds. The saturation run
reports the same metric separately because it deliberately holds all slots.
The simulator reads pending rider IDs to decide who polls. All offer data
and state changes go through the HTTP API. It checks the full reservation
history for overlaps, duplicate assignments, invalid slots, late or unpaid
accepts and unreleased capacity. Every tenth order has an SSE observer.
All 30 must see sequential milestones and delivery without resets or
premature disconnects. Start with an empty actor table. The test leaves
its data for inspection.

```bash
export COMPOSE_PROJECT_NAME="tomato-paced-$(date +%s)"
export ENABLE_EVAL=true GEMINI_API_KEY='' WEBHOOK_SECRET=$(openssl rand -hex 32)
docker compose up -d --build --wait
docker compose --profile test build checks
docker compose run --rm --no-deps -e ENABLE_EVAL -e WEBHOOK_SECRET checks \
  python -m tests.dispatch_load --url http://proxy:8080
```

To measure support traffic alongside the paced profile, add `--support-burst`
on a fresh stack with no Gemini key. This sends six bursts of 20 questions
and prints the 200 and 429 counts. Compare with the API flag off and on.
Any throttled delivery operation fails the run.

Add `--mixed` for distinct delivery pins along and opposite the same route.
The simulator queries riders with two assignments and reports formed pairs,
modeled distance saved and per-customer delay. It checks for a disabled
endpoint in control runs. Combine it with `--support-burst` to exercise both.

For the saturation test, stop the first stack and use a new project.
It holds 200 assignments, checks that 100 orders are waiting, releases
20 slots and drains the queue.

```bash
docker compose down
export COMPOSE_PROJECT_NAME="tomato-saturation-$(date +%s)"
docker compose up -d --build --wait
docker compose --profile test build checks
docker compose run --rm --no-deps -e ENABLE_EVAL -e WEBHOOK_SECRET checks \
  python -m tests.dispatch_load --url http://proxy:8080 --burst
docker compose down
```

Use the default disabled evaluation mode for the regular test suite so the
background worker leaves synthetic orders to the individual tests.
